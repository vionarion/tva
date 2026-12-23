"""Office commands: ideas, todo, wishlist and the schedule view."""

import hashlib
import logging
import re
import subprocess
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..constants import TELEGRAM_LIMIT
from ..schedule import overview_ru

log = logging.getLogger(__name__)


class OfficeMixin:
    def _ideas_sections(self) -> list[tuple[str, str, str]]:
        """office/ideas/*.md (one file per category) split into (category, ## heading, body)."""
        result = []
        for path in sorted((self.office / "ideas").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            title = re.search(r"^# +(.+)$", text, flags=re.M)
            category = title.group(1).strip() if title else path.stem
            parts = re.split(r"^## +(.+)$", text, flags=re.M)
            result += [(category, parts[i].strip(), parts[i + 1].strip()) for i in range(1, len(parts) - 1, 2)]
        return result

    async def cmd_todo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        found = [(c, b) for c, h, b in self._ideas_sections() if h.lower().startswith("не доделано")]
        text = "\n\n".join(f"📌 {c}\n\n{b}" for c, b in found) or "Хвостов нет 🎉"
        await self.send(self._cid(update), text)
        await self._send_done_button(self._cid(update), "todo")

    async def cmd_ideas(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        icons = {"сейчас в работе": "🔨", "заморожено": "❄️", "идеи на потом": "💡", "сделано": "✅"}
        blocks = []
        for category, heading, body in self._ideas_sections():
            if heading.lower().startswith("не доделано"):
                continue  # that's /todo
            icon = next((i for k, i in icons.items() if heading.lower().startswith(k)), "•")
            blocks.append(f"{icon} {category} — {heading}\n\n{body}")
        text = "\n\n".join(blocks) or "Идей пока нет."
        await self.send(self._cid(update), text + "\n\nНовая идея: напиши «в идеи …». Хвосты — /todo")
        await self._send_done_button(self._cid(update), "ideas")

    # Ticking items off /todo and /ideas with buttons. An item is a "- " line plus its indented continuation.
    def _idea_items(self, stem: str, kind: str) -> list[tuple[int, int, str]]:
        """(first line, end line, text) of each item in ideas/<stem>.md shown by /todo (kind "todo") or /ideas."""
        lines = (self.office / "ideas" / f"{stem}.md").read_text(encoding="utf-8").splitlines()
        items, heading, i = [], "", 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("## "):
                heading = line[3:].strip().lower()
            todo = heading.startswith("не доделано")
            wanted = todo if kind == "todo" else not todo and not heading.startswith("сделано")
            if line.startswith("- ") and heading and wanted:
                end = i + 1
                while end < len(lines) and lines[end].startswith("  ") and lines[end].strip():
                    end += 1
                items.append((i, end, "\n".join(lines[i:end])))
                i = end
                continue
            i += 1
        return items

    def _idea_done(self, stem: str, kind: str, n: int, digest: str) -> str | None:
        """Move item n to the "## Сделано" section of its file and commit. Returns the item's first line."""
        path = self.office / "ideas" / f"{stem}.md"
        items = self._idea_items(stem, kind)
        if n >= len(items) or hashlib.md5(items[n][2].encode(), usedforsecurity=False).hexdigest()[:6] != digest:
            return None  # the list changed since the buttons were drawn
        start, end, text = items[n]
        lines = path.read_text(encoding="utf-8").splitlines()
        del lines[start:end]
        first = re.sub(r"^- *(💡|🔨|❄️|📝|✅)? *", "", text.splitlines()[0])
        done = f"- ✅ {first} (отмечено {datetime.now(self.config.tz):%Y-%m-%d})"
        if "## Сделано" in lines:
            pos = lines.index("## Сделано") + 1
            if pos < len(lines) and not lines[pos].strip():
                pos += 1
            lines.insert(pos, done)
        else:
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ["", "## Сделано", "", done]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.office), "commit", "-qm", f"Отмечено сделанным: {first[:60]}", "--", str(path)],
                       capture_output=True)
        return first

    async def _send_done_button(self, chat_id: int, kind: str) -> None:
        text, keyboard = self._done_view(kind, None)
        await self.application.bot.send_message(chat_id, text, reply_markup=keyboard)

    def _done_view(self, kind: str, stem: str | None) -> tuple[str, InlineKeyboardMarkup]:
        """Buttons: categories with something to tick off, or the items of one category."""
        if stem is None:
            rows = []
            for path in sorted((self.office / "ideas").glob("*.md")):
                count = len(self._idea_items(path.stem, kind))
                if count:
                    title = re.search(r"^# +(.+)$", path.read_text(encoding="utf-8"), flags=re.M)
                    name = title.group(1).strip() if title else path.stem
                    rows.append([InlineKeyboardButton(f"{name} ({count})", callback_data=f"idx:c:{kind}:{path.stem}")])
            return "✅ Отметить сделанное — выбери категорию:", InlineKeyboardMarkup(rows)
        rows = []
        for n, (_, _, text) in enumerate(self._idea_items(stem, kind)):
            label = re.sub(r"^- *(💡|🔨|❄️|📝)? *", "", text.splitlines()[0])[:45]
            digest = hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()[:6]
            rows.append([InlineKeyboardButton(f"✅ {label}", callback_data=f"idx:d:{kind}:{stem}:{n}:{digest}")])
        rows.append([InlineKeyboardButton("« Категории", callback_data=f"idx:m:{kind}")])
        return "Нажми на пункт, который сделан — он переедет в «Сделано»:", InlineKeyboardMarkup(rows)

    async def cmd_wishlist(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        try:
            text = (self.office / "wishlist.md").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            text = "Вишлист пуст."
        await self.send(self._cid(update), text + "\n\nНовая хотелка: просто скажи «хочу …».")

    async def cmd_schedule(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        text, keyboard = self._schedule_view(chat_id, "all")
        await self.application.bot.send_message(chat_id, text[:TELEGRAM_LIMIT], reply_markup=keyboard)

    def _schedule_view(self, chat_id: int, view: str) -> tuple[str, InlineKeyboardMarkup]:
        """Text and buttons for /schedule: view is "all", "today" or "manage"."""
        tasks = self.schedule.tasks(chat_id)
        if view == "manage":
            rows = []
            for t in tasks:
                name = (t["name"] or t["text"].splitlines()[0])[:28]
                if t["enabled"]:
                    rows.append([InlineKeyboardButton(f"⏸ {name}", callback_data=f"sch:t:{t['id']}"),
                                 InlineKeyboardButton("▶️ Сейчас", callback_data=f"sch:r:{t['id']}")])
                else:
                    rows.append([InlineKeyboardButton(f"✅ Включить: {name}", callback_data=f"sch:t:{t['id']}")])
            rows.append([InlineKeyboardButton("« Назад к расписанию", callback_data="sch:all")])
            text = ("⚙️ Управление расписанием\n\n⏸ — выключить, ▶️ Сейчас — запустить вне очереди, "
                    "✅ Включить — вернуть выключенное.")
            return text, InlineKeyboardMarkup(rows)
        text = overview_ru(tasks, self.config.tz, self.schedule.failures(tasks), today_only=view == "today")
        other = ("📋 Всё расписание", "sch:all") if view == "today" else ("📅 На сегодня", "sch:today")
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(other[0], callback_data=other[1]),
                                          InlineKeyboardButton("⚙️ Управлять", callback_data="sch:manage")]])
        return text, keyboard
