"""The office schedule: reminders, department agents and scripts in one SQLite database.

The bot checks it every few seconds, so a task added from the shell or with sqlite3 runs without a
restart. Shell usage (the agent's own Bash goes through command approval, so script tasks can only
be added this way, never by a tool call):

    python -m agent_bot.schedule list
    python -m agent_bot.schedule add --kind script --department guard --cron "*/30 * * * *" \\
        --notify error --name "hosting check" -- ./check.sh
    python -m agent_bot.schedule add --kind agent --department reports --cron "0 8 * * *" \\
        -- "Prepare the morning report"
    python -m agent_bot.schedule disable|enable|rm <id>
    python -m agent_bot.schedule runs [<id>]
"""

import argparse
import json
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger

KINDS = ("notify", "agent", "script")
NOTIFY = ("always", "error", "never")
MAX_OUTPUT = 20_000  # characters of script output / agent reply kept per run

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id             TEXT PRIMARY KEY,
    chat_id        INTEGER NOT NULL,
    name           TEXT NOT NULL DEFAULT '',
    kind           TEXT NOT NULL,              -- notify | agent | script
    text           TEXT NOT NULL,              -- message, instruction for the agent, or shell command
    department     TEXT NOT NULL DEFAULT '',   -- office/departments/<name>; empty = the main chat
    cron           TEXT NOT NULL DEFAULT '',   -- crontab expression for recurring tasks
    repeat_minutes REAL NOT NULL DEFAULT 0,    -- or a fixed interval
    next_run       TEXT NOT NULL,              -- local ISO time
    notify         TEXT NOT NULL DEFAULT 'always',  -- when to message the user: always | error | never
    enabled        INTEGER NOT NULL DEFAULT 1,
    created        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id  TEXT NOT NULL,
    started  TEXT NOT NULL,
    finished TEXT,
    status   TEXT,                             -- ok | error | timeout | interrupted
    output   TEXT
);
CREATE INDEX IF NOT EXISTS runs_task ON runs (task_id, id);
"""


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


class Schedule:
    def __init__(self, path: Path, tz: ZoneInfo):
        self.path = path
        self.tz = tz
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)
        os.chmod(self.path, 0o600)  # reminders and task text can hold personal details: owner-only

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:  # commits, or rolls back on error
                yield db
        finally:
            db.close()

    def now(self) -> datetime:
        return datetime.now(self.tz).replace(microsecond=0)

    # ---------- tasks ----------
    def next_time(self, task: dict, after: datetime) -> datetime | None:
        """When a recurring task fires next after `after`; None for one-off tasks."""
        if task["cron"]:
            trigger = CronTrigger.from_crontab(task["cron"], timezone=self.tz)
            return trigger.get_next_fire_time(None, after + timedelta(seconds=1))
        if task["repeat_minutes"]:
            interval = timedelta(minutes=task["repeat_minutes"])
            t = datetime.fromisoformat(task["next_run"])
            while t <= after:  # catch up after downtime without firing a burst
                t += interval
            return t
        return None

    def add(
        self,
        chat_id: int,
        kind: str,
        text: str,
        *,
        when: datetime | None = None,
        cron: str = "",
        repeat_minutes: float = 0,
        department: str = "",
        notify: str = "always",
        name: str = "",
    ) -> dict:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if notify not in NOTIFY:
            raise ValueError(f"notify must be one of {', '.join(NOTIFY)}")
        if department and (Path(department).name != department or department.startswith(".")):
            raise ValueError("department must be a plain folder name under office/departments")
        now = self.now()
        task = {
            "id": uuid.uuid4().hex[:8], "chat_id": chat_id, "name": name, "kind": kind, "text": text,
            "department": department, "cron": cron.strip(), "repeat_minutes": float(repeat_minutes or 0),
            "next_run": "", "notify": notify, "enabled": 1, "created": _iso(now),
        }
        if task["cron"]:
            CronTrigger.from_crontab(task["cron"], timezone=self.tz)  # raises ValueError if invalid
            first = self.next_time(task, now)
        elif when is not None:
            first = when.replace(tzinfo=self.tz) if when.tzinfo is None else when.astimezone(self.tz)
            if first <= now:
                raise ValueError(f"That time ({_iso(first)}) is in the past.")
        elif task["repeat_minutes"]:
            first = now + timedelta(minutes=task["repeat_minutes"])
        else:
            raise ValueError("Give a time, a cron expression or a repeat interval.")
        task["next_run"] = _iso(first)
        with self._db() as db:
            db.execute(
                f"INSERT INTO tasks ({', '.join(task)}) VALUES ({', '.join('?' * len(task))})",
                list(task.values()),
            )
        return task

    def get(self, task_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def tasks(self, chat_id: int | None = None) -> list[dict]:
        """All tasks with their last run, soonest first."""
        sql = """SELECT t.*, r.status AS last_status, r.started AS last_started FROM tasks t
                 LEFT JOIN runs r ON r.id = (SELECT MAX(id) FROM runs WHERE task_id = t.id)"""
        args: tuple = ()
        if chat_id is not None:
            sql += " WHERE t.chat_id = ?"
            args = (chat_id,)
        with self._db() as db:
            rows = [dict(r) for r in db.execute(sql, args)]
        return sorted(rows, key=lambda t: (not t["enabled"], t["next_run"]))

    def departments(self) -> dict[str, int]:
        """Department name -> the chat (or forum topic key) its jobs report to."""
        with self._db() as db:
            rows = db.execute("SELECT department, chat_id FROM tasks WHERE department != '' ORDER BY department").fetchall()
        return {r["department"]: r["chat_id"] for r in rows}

    def move_department(self, department: str, chat_id: int) -> int:
        with self._db() as db:
            return db.execute("UPDATE tasks SET chat_id = ? WHERE department = ?", (chat_id, department)).rowcount

    def remove(self, task_id: str) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM tasks WHERE id = ?", (task_id,)).rowcount > 0

    def set_enabled(self, task_id: str, enabled: bool) -> bool:
        task = self.get(task_id)
        if task is None:
            return False
        next_run = task["next_run"]
        if enabled and (task["cron"] or task["repeat_minutes"]):
            next_run = _iso(self.next_time(task, self.now()))  # don't fire for the time it was off
        with self._db() as db:
            db.execute("UPDATE tasks SET enabled = ?, next_run = ? WHERE id = ?", (int(enabled), next_run, task_id))
        return True

    def run_now(self, task_id: str) -> bool:
        """Make an enabled task due right away; recurring ones then continue on their usual times."""
        with self._db() as db:
            return db.execute(
                "UPDATE tasks SET next_run = ? WHERE id = ? AND enabled = 1", (_iso(self.now()), task_id)
            ).rowcount > 0

    def failures(self, tasks: list[dict]) -> dict[str, str]:
        """Task id -> first line of the output of its last run, for tasks whose last run failed."""
        out = {}
        for t in tasks:
            if t.get("last_status") not in ("error", "timeout"):
                continue
            last = self.runs(t["id"], limit=1)
            text = (last[0].get("output") or "").strip() if last else ""
            line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            reason = "не уложилось по времени" if t["last_status"] == "timeout" else (line or "без подробностей")
            out[t["id"]] = reason if len(reason) <= 100 else reason[:97].rstrip() + "…"
        return out

    def take_due(self) -> list[dict]:
        """Tasks due now. Recurring ones move to their next time, one-off ones are deleted."""
        now = self.now()
        due = []
        with self._db() as db:
            for row in db.execute("SELECT * FROM tasks WHERE enabled = 1").fetchall():
                task = dict(row)
                if datetime.fromisoformat(task["next_run"]) > now:
                    continue
                due.append(task)
                following = self.next_time(task, now)
                if following is None:
                    db.execute("DELETE FROM tasks WHERE id = ?", (task["id"],))
                else:
                    db.execute("UPDATE tasks SET next_run = ? WHERE id = ?", (_iso(following), task["id"]))
        return due

    # ---------- run history ----------
    def start_run(self, task_id: str) -> int:
        with self._db() as db:
            return db.execute(
                "INSERT INTO runs (task_id, started) VALUES (?, ?)", (task_id, _iso(self.now()))
            ).lastrowid

    def finish_run(self, run_id: int, status: str, output: str) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE runs SET finished = ?, status = ?, output = ? WHERE id = ?",
                (_iso(self.now()), status, output[-MAX_OUTPUT:], run_id),
            )

    def mark_interrupted(self) -> int:
        """Runs cut off by a restart of the bot."""
        with self._db() as db:
            return db.execute(
                "UPDATE runs SET status = 'interrupted', finished = ? WHERE finished IS NULL", (_iso(self.now()),)
            ).rowcount

    def runs(self, task_id: str | None = None, limit: int = 10) -> list[dict]:
        sql, args = "SELECT * FROM runs", ()
        if task_id:
            sql, args = sql + " WHERE task_id = ?", (task_id,)
        with self._db() as db:
            return [dict(r) for r in db.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))]

    def import_reminders(self, path: Path) -> int:
        """Move reminders from the old reminders.json into the database (once)."""
        if not path.exists():
            return 0
        old = json.loads(path.read_text(encoding="utf-8") or "[]")
        now = self.now()
        for r in old:
            when = max(datetime.fromisoformat(r["when"]), now + timedelta(seconds=5))
            task = {
                "id": r["id"], "chat_id": r["chat_id"], "name": "", "text": r["text"],
                "kind": "agent" if r.get("mode") == "agent_task" else "notify", "department": "", "cron": "",
                "repeat_minutes": float(r.get("repeat_minutes") or 0), "next_run": _iso(when),
                "notify": "always", "enabled": 1, "created": _iso(now),
            }
            with self._db() as db:
                db.execute(
                    f"INSERT OR IGNORE INTO tasks ({', '.join(task)}) VALUES ({', '.join('?' * len(task))})",
                    list(task.values()),
                )
        path.rename(path.with_name(path.name + ".imported"))
        return len(old)


def describe(task: dict) -> str:
    """One line per task for Telegram and the shell."""
    when = f"cron {task['cron']}" if task["cron"] else (
        f"every {task['repeat_minutes']:g} min" if task["repeat_minutes"] else "once"
    )
    where = f" [{task['department']}]" if task["department"] else ""
    off = "⏸ " if not task["enabled"] else ""
    last = f", last {task['last_status']} {task['last_started']}" if task.get("last_status") else ""
    title = task["name"] or task["text"].splitlines()[0][:80]
    return f"{off}{task['id']} {task['kind']}{where}: {title} — next {task['next_run']} ({when}{last})"


RU_DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
CRON_DAYS = {"0": "вс", "7": "вс", "sun": "вс", "1": "пн", "mon": "пн", "2": "вт", "tue": "вт", "3": "ср",
             "wed": "ср", "4": "чт", "thu": "чт", "5": "пт", "fri": "пт", "6": "сб", "sat": "сб"}


def _cron_ru(cron: str) -> str:
    """Common crontab shapes in plain Russian; anything else is shown as is."""
    parts = cron.split()
    if len(parts) != 5 or parts[2:4] != ["*", "*"]:
        return f"cron {cron}"
    m, h, _, _, dow = parts
    if m.startswith("*/") and h == "*" and dow == "*":
        return f"каждые {m[2:]} мин"
    if not m.isdigit():
        return f"cron {cron}"
    if h.startswith("*/"):
        when = f"каждые {h[2:]} ч" + (f" (в :{int(m):02d})" if m != "0" else "")
    elif "-" in h and h.replace("-", "").isdigit():
        a, b = h.split("-")
        when = f"каждый час с {int(a):02d}:{int(m):02d} до {int(b):02d}:{int(m):02d}"
    elif h.replace(",", "").isdigit():
        when = "в " + ", ".join(f"{int(x):02d}:{int(m):02d}" for x in h.split(","))
    else:
        return f"cron {cron}"
    if dow == "*":
        return ("ежедневно " if when.startswith("в ") else "") + when
    days = [CRON_DAYS.get(d.lower()) for d in dow.split(",")]
    return f"{', '.join(days)} {when}" if all(days) else f"cron {cron}"


def _when_ru(iso: str, tz) -> str:
    t = datetime.fromisoformat(iso).astimezone(tz)
    today = datetime.now(tz).date()
    day = {0: "сегодня", 1: "завтра"}.get((t.date() - today).days, f"{RU_DAYS[t.weekday()]} {t:%d.%m}")
    return f"{day} {t:%H:%M}"


def _title(t: dict, limit: int = 70) -> str:
    title = t["name"] or t["text"].splitlines()[0]
    return title if len(title) <= limit else title[: limit - 3].rstrip() + "…"


def overview_ru(tasks: list[dict], tz, failures: dict[str, str] | None = None, today_only: bool = False) -> str:
    """The /schedule message: failing jobs first, then upcoming one-off items, recurring jobs, paused ones.

    failures maps task id -> short reason of its last failed run; today_only keeps what happens today."""
    icons = {"ok": "✅", "error": "❌", "timeout": "⌛", "interrupted": "⚠️"}
    kinds = {"notify": "🔔", "agent": "🤖", "script": "⚙️"}
    failures = failures or {}
    today = datetime.now(tz).date()
    failed, once, recurring, paused = [], [], [], []
    for t in tasks:
        title = _title(t)
        is_today = datetime.fromisoformat(t["next_run"]).astimezone(tz).date() == today
        if t["enabled"] and t["id"] in failures:
            failed.append(f"❌ {title}\n   {failures[t['id']]}")
        if today_only and (not t["enabled"] or not is_today):
            continue
        if not t["enabled"]:
            paused.append(f"• {title}")
        elif t["cron"] or t["repeat_minutes"]:
            how = _cron_ru(t["cron"]) if t["cron"] else f"каждые {t['repeat_minutes']:g} мин"
            status = icons.get(t.get("last_status") or "", "·")
            recurring.append(f"{status} {title}\n   {how}, дальше {_when_ru(t['next_run'], tz)}")
        else:
            once.append(f"{kinds.get(t['kind'], '•')} {_when_ru(t['next_run'], tz)} — {title}")
    blocks = []
    if failed:
        blocks.append("❗ Упало при последнем запуске\n" + "\n".join(failed))
    if once:
        blocks.append(("📅 Сегодня" if today_only else "📅 Ближайшее") + "\n" + "\n".join(once))
    elif today_only:
        blocks.append("📅 Сегодня разовых напоминаний и задач нет")
    if recurring:
        blocks.append("🔁 Регулярно" + (" (сегодня)" if today_only else "") + "\n" + "\n".join(recurring))
    if paused:
        blocks.append("⏸ Выключено\n" + "\n".join(paused))
    if not blocks:
        return "Расписание пустое."
    legend = "✅ последний запуск прошёл, ❌ с ошибкой · 🔔 напоминание, 🤖 задача для меня"
    return "\n\n".join(blocks) + "\n\n" + legend


def office_dir() -> Path:
    return Path(os.environ.get("OFFICE_DIR") or Path(os.environ.get("WORKSPACE_DIR", "/workspace")) / "office")


def open_schedule() -> Schedule:
    return Schedule(office_dir() / "schedule.db", ZoneInfo(os.environ.get("TZ", "UTC")))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="schedule", description="Manage the office schedule.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    add = sub.add_parser("add")
    add.add_argument("--kind", choices=KINDS, required=True)
    add.add_argument("--department", default="")
    add.add_argument("--cron", default="", help='crontab expression, e.g. "0 8 * * *"')
    add.add_argument("--every", type=float, default=0, help="repeat interval in minutes")
    add.add_argument("--at", default="", help="local ISO time for a one-off task")
    add.add_argument("--notify", choices=NOTIFY, default="always")
    add.add_argument("--name", default="")
    add.add_argument("--chat", type=int, default=0, help="Telegram chat id (default: first allowed user)")
    add.add_argument("text", nargs="+")
    for cmd in ("rm", "enable", "disable"):
        sub.add_parser(cmd).add_argument("id")
    runs = sub.add_parser("runs")
    runs.add_argument("id", nargs="?")
    runs.add_argument("--full", action="store_true", help="print the whole output")
    args = p.parse_args(argv)

    schedule = open_schedule()
    if args.cmd == "list":
        print("\n".join(describe(t) for t in schedule.tasks()) or "The schedule is empty.")
    elif args.cmd == "add":
        chat = args.chat or int(os.environ.get("ALLOWED_USER_IDS", "0").split(",")[0] or 0)
        if not chat:
            p.error("no --chat and no ALLOWED_USER_IDS in the environment")
        try:
            task = schedule.add(
                chat, args.kind, " ".join(args.text), when=datetime.fromisoformat(args.at) if args.at else None,
                cron=args.cron, repeat_minutes=args.every, department=args.department,
                notify=args.notify, name=args.name,
            )
        except ValueError as e:
            p.error(str(e))
        print("Added", describe(task))
    elif args.cmd == "rm":
        print("Removed." if schedule.remove(args.id) else "No such task.")
    elif args.cmd in ("enable", "disable"):
        print("Done." if schedule.set_enabled(args.id, args.cmd == "enable") else "No such task.")
    elif args.cmd == "runs":
        for r in schedule.runs(args.id):
            output = (r["output"] or "").strip()
            print(f"#{r['id']} {r['task_id']} {r['started']} → {r['finished'] or 'running'} {r['status'] or ''}")
            if output:
                print("  " + (output if args.full else output[-500:]).replace("\n", "\n  "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
