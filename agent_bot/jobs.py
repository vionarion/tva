"""Scheduled jobs: the tick loop, scripts and department agents."""

import asyncio
import contextlib
import logging
import os
import re
import signal
from datetime import datetime, timedelta
from pathlib import Path

from telegram.error import TelegramError
from telegram.ext import (
    ContextTypes,
)

from .constants import REPORT_LIMIT, SCRIPT_TIMEOUT
from .tools import BACKGROUND_DEPARTMENT
from .telegram_io import TaskIO

log = logging.getLogger(__name__)


class JobsMixin:
    # ---------- schedule (office/schedule.db) ----------
    async def _tick(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Start the jobs that are due. The database is the source of truth, so edits need no restart."""
        if not self._in_quiet_hours():
            await self._flush_quiet_queue()
        await self._restart_if_idle()
        try:
            due = self.schedule.take_due()
        except Exception:
            log.exception("Could not read the schedule")
            return
        for task in due:
            if task["id"] in self.active_jobs:
                log.warning("Task %s is still running; skipping this run", task["id"])
                continue
            self.active_jobs[task["id"]] = asyncio.create_task(self._run_job(task))

    async def _run_job(self, task: dict) -> None:
        run_id = self.schedule.start_run(task["id"])
        status, output = "error", ""
        try:
            if task["kind"] == "notify":
                await self.send(task["chat_id"], f"⏰ {task['text']}")
                status = "ok"
            elif task["kind"] == "script":
                status, output = await self._run_script(task)
            elif task["department"] and self.agent.limited():
                status, output = self._postpone(task)
            elif task["department"]:
                status, output = await self._run_department(task)
            else:  # an agent task without a department runs in the chat, with its context
                await self.run_turn(
                    task["chat_id"],
                    f"Scheduled task {task['id']} is due now. Carry it out and report the result:\n{task['text']}",
                    voice=False,
                )
                status = "ok"
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        except Exception as e:
            log.exception("Scheduled task %s failed", task["id"])
            output = f"{type(e).__name__}: {e}"
        finally:
            self.schedule.finish_run(run_id, status, output)
            self.active_jobs.pop(task["id"], None)

        reports = task["kind"] == "script" or task["department"]
        if status in ("interrupted", "postponed", "skipped"):
            reports = False
        if reports and output.strip():
            source = task["department"] or "schedule"
            self.history.log(task["chat_id"], "assistant", source, f"{task['name'] or task['text'][:60]}: {output}")
        if status == "postponed" and task["department"] == BACKGROUND_DEPARTMENT:
            with contextlib.suppress(TelegramError):
                await self.notify_quiet(task["chat_id"], f"⏸ {task['name']}: лимит подписки исчерпан, задача сохранена "
                                                 f"и сама запустится после сброса лимита.")
        if reports and (task["notify"] == "always" or (task["notify"] == "error" and status != "ok")):
            title = task["name"] or task["department"] or task["text"][:60]
            body = output.strip() or "(no output)"
            if task["kind"] == "script" and len(body) > REPORT_LIMIT:
                body = "…" + body[-REPORT_LIMIT:]
            icon = "📋" if status == "ok" else "⚠️"
            # Error reports from the "server" department (outages, failed checks) go out immediately,
            # even in quiet hours; everything else can wait and be bundled into one message.
            immediate = task["department"] == "server" and status != "ok"
            try:
                if immediate:
                    await self.send(task["chat_id"], f"{icon} {title} [{status}]\n\n{body}")
                else:
                    await self.notify_quiet(task["chat_id"], f"{icon} {title} [{status}]\n\n{body}")
            except TelegramError as e:
                log.warning("Could not report task %s: %s", task["id"], e)

    def _postpone(self, task: dict) -> tuple[str, str]:
        """Department agents pause while the subscription limit is out (no backup model for them).
        A one-off job moves to just after the reset; a recurring one skips this run."""
        if task["cron"] or task["repeat_minutes"]:
            return "skipped", "Subscription limit exhausted; skipped this run."
        resets = self.agent.usage.resets_at()
        when = (datetime.fromtimestamp(resets + 60, self.config.tz) if resets
                else datetime.now(self.config.tz) + timedelta(hours=1))
        moved = self.schedule.add(
            task["chat_id"], task["kind"], task["text"], when=when,
            department=task["department"], notify=task["notify"], name=task["name"],
        )
        return "postponed", f"Subscription limit exhausted; moved to {moved['next_run']} as {moved['id']}."

    def _department_dir(self, task: dict) -> Path:
        folder = self.office / "departments" / task["department"]
        return folder if task["department"] and folder.is_dir() else self.office

    async def _run_script(self, task: dict) -> tuple[str, str]:
        proc = await asyncio.create_subprocess_shell(
            task["text"],
            cwd=self._department_dir(task),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,  # its own process group, so a timeout kills the whole script
            env={**os.environ, "OFFICE_DIR": str(self.office), "TASK_ID": task["id"]},
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), SCRIPT_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError) as e:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if isinstance(e, asyncio.CancelledError):
                raise
            return "timeout", f"Killed after {SCRIPT_TIMEOUT} s."
        output = out.decode(errors="replace")
        if proc.returncode and (self.stopping or proc.returncode == -signal.SIGTERM):
            # systemd stopped the whole service, script included (its SIGTERM can arrive before ours
            # is handled); the script runs again after the restart.
            return "interrupted", f"{output}\n(cut off by the bot's restart)"
        if proc.returncode:
            return "error", f"{output}\n(exit code {proc.returncode})"
        return "ok", output

    async def _run_department(self, task: dict) -> tuple[str, str]:
        folder = self._department_dir(task)
        instructions_file = folder / "INSTRUCTIONS.md"
        instructions = ""
        if folder != self.office and instructions_file.is_file():
            instructions = instructions_file.read_text(encoding="utf-8")
        try:
            async with self.agent_slots:
                reply = await self.agent.handle_task(
                    task["chat_id"], task["department"], instructions, task["text"], TaskIO(self, task["chat_id"])
                )
        except Exception as e:
            if not self._hit_limit(str(e)):
                raise
            reply = f"⚠️ {e}"
        if reply.startswith("⚠️") and self._hit_limit(reply):
            # Cut off by the Claude subscription limit, not a real failure: run it again after the reset.
            return self._postpone(task)
        return ("error" if reply.startswith("⚠️") else "ok"), reply

    def _hit_limit(self, text: str) -> bool:
        return self.agent.limited() or bool(re.search(r"hit your .*limit|limit reached", text, re.I))
