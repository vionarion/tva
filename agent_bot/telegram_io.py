"""Telegram side of one agent turn: progress message, reactions, files, cards and approvals."""

import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import BadRequest, TelegramError

from .constants import APPROVAL_TIMEOUT, PROGRESS_EDIT_INTERVAL, PROGRESS_LINES, TELEGRAM_LIMIT

if TYPE_CHECKING:
    from .bot import VoiceAgentBot

log = logging.getLogger(__name__)


class TelegramIO:
    """ChatIO implementation for one Telegram chat and one agent turn.

    Progress is shown in a single "Working…" message that is edited as the agent works
    and finally replaced by the answer.
    """

    def __init__(self, bot_app: "VoiceAgentBot", chat_id: int, message: Message | None = None):
        self.app = bot_app
        self.chat_id = chat_id
        self.message = message  # the user's message; its reaction shows what the agent is doing
        self.reaction = ""
        self.lines: list[str] = []
        self.status: Message | None = None
        self._last_edit = 0.0
        self._flush_task: asyncio.Task | None = None

    @property
    def bot(self):
        return self.app.application.bot

    async def notify(self, text: str) -> None:
        await self.app.send(self.chat_id, text)

    async def progress(self, line: str) -> None:
        self.lines.append(line)
        wait = PROGRESS_EDIT_INTERVAL - (time.monotonic() - self._last_edit)
        if wait <= 0:
            await self._render()
        elif self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._render_later(wait))

    async def react(self, emoji: str) -> None:
        if self.message is None or emoji == self.reaction:
            return
        self.reaction = emoji
        try:
            await self.message.set_reaction(emoji)
        except TelegramError as e:
            log.warning("Reaction failed: %s", e)

    async def _render_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._render()

    async def _render(self) -> None:
        shown = self.lines[-PROGRESS_LINES:]
        hidden = len(self.lines) - len(shown)
        text = "⏳ Working…\n" + (f"… {hidden} earlier steps\n" if hidden else "") + "\n".join(shown)
        self._last_edit = time.monotonic()
        try:
            if self.status is None:
                self.status = await self.bot.send_message(self.chat_id, text[:TELEGRAM_LIMIT])
            else:
                await self.status.edit_text(text[:TELEGRAM_LIMIT])
        except TelegramError as e:
            # Progress edits are best effort; a dropped Telegram connection must
            # not turn an otherwise successful agent run into a failed turn.
            if not isinstance(e, BadRequest) or "not modified" not in str(e).lower():
                log.warning("Progress update failed: %s", e)

    async def finish(self, reply: str) -> None:
        """Replace the progress message with the final reply (or send it if there was none)."""
        if self._flush_task:
            self._flush_task.cancel()
        reply = reply or "(empty)"
        if self.status is not None:
            try:
                if len(reply) <= TELEGRAM_LIMIT:
                    await self.status.edit_text(reply)
                    self.app.speak_later(self.chat_id, reply)
                    return
                await self.status.delete()
            except BadRequest:
                pass
        await self.app.send(self.chat_id, reply)
        self.app.speak_later(self.chat_id, reply)

    async def send_file(self, path: Path, caption: str) -> None:
        with path.open("rb") as f:
            if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} and path.stat().st_size < 10_000_000:
                await self.bot.send_photo(self.chat_id, f, caption=caption[:1000] or None)
            else:
                await self.bot.send_document(self.chat_id, f, filename=path.name, caption=caption[:1000] or None)

    async def flash_card(self, question: str, answer: str, seconds: int, hint: str) -> None:
        """Show question + answer, then after `seconds` edit the answer away (memorisation drills)."""
        question = question[: TELEGRAM_LIMIT // 3]
        sent = await self.bot.send_message(self.chat_id, f"{question}\n\n{answer}"[:TELEGRAM_LIMIT])

        async def expire() -> None:
            await asyncio.sleep(seconds)
            try:
                await sent.edit_text(question or "…")
            except TelegramError as e:
                log.warning("Flash card edit failed: %s", e)
            if hint:  # a new message, so the user gets a notification that it is time to answer
                await self.app.send(self.chat_id, hint)

        task = asyncio.create_task(expire())
        self.app._speech_tasks.add(task)
        task.add_done_callback(self.app._speech_tasks.discard)

    async def ask_approval(self, command: str) -> bool:
        approval_id = uuid.uuid4().hex[:12]
        future = asyncio.get_running_loop().create_future()
        self.app.approvals[approval_id] = future
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Run", callback_data=f"ok:{approval_id}"),
            InlineKeyboardButton("❌ Deny", callback_data=f"no:{approval_id}"),
        ]])
        await self.app.application.bot.send_message(
            self.chat_id, f"Run this command?\n\n$ {command[:3500]}", reply_markup=keyboard
        )
        try:
            return await asyncio.wait_for(future, timeout=APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            await self.notify("⌛ No answer, command skipped.")
            return False
        finally:
            self.app.approvals.pop(approval_id, None)


class TaskIO(TelegramIO):
    """ChatIO for a scheduled department agent: no live progress, the report arrives as one message."""

    async def progress(self, line: str) -> None:
        log.info("background job in chat %s: %s", self.chat_id, line)
