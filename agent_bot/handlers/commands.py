"""Slash commands: provider/account/model settings, logins, usage, memory, todo/ideas, schedule."""

import logging

from telegram import Update
from telegram.ext import ContextTypes

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4000

COMMANDS = [
    ("new", "start a fresh conversation"),
    ("stop", "stop the current task"),
    ("duty", "where departments report (use in a topic)"),
    ("bgreports", "background task reports come to this topic"),
    ("provider", "choose the AI provider"),
    ("account", "switch the Claude account"),
    ("model", "choose the active provider model"),
    ("effort", "choose how hard it thinks"),
    ("fallback", "backup model when the Claude limit is out"),
    ("language", "choose voice/response language (en/ru)"),
    ("voice", "spoken replies on or off"),
    ("usage", "usage and subscription limits"),
    ("memory", "what I remember"),
    ("schedule", "reminders and scheduled jobs"),
    ("todo", "unfinished things (долги)"),
    ("ideas", "ideas bank"),
    ("wishlist", "things you want"),
]


class CommandsMixin:
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {uid}.")
            return
        await update.message.reply_text(
            "👋 Ready. Send me a voice note, text, photo or file and I'll take care of it.\n\n"
            + "\n".join(f"/{name} – {desc}" for name, desc in COMMANDS)
        )

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        self.agent.reset(self._cid(update))
        await update.message.reply_text("🧹 New conversation started (long-term memory kept).")

    async def cmd_duty(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/duty — show where each department reports; /duty <dept> — report to this topic; /duty <dept> main — back."""
        if not self._allowed(update):
            return
        here = self._cid(update)
        main = self.config.allowed_user_ids and min(self.config.allowed_user_ids)
        depts = self.schedule.departments()
        args = context.args or []
        if not args:
            lines = [f"{d}: {'эта тема' if c == here else ('личный чат' if c == main else 'другая тема')}" for d, c in depts.items()]
            await update.message.reply_text("Куда пишут отделы:\n" + "\n".join(lines) + "\n\n/duty <отдел> — в эту тему, /duty <отдел> main — обратно в личный чат")
            return
        name = args[0]
        if name not in depts:
            await update.message.reply_text("Нет такого отдела. Список: " + ", ".join(depts))
            return
        target = main if len(args) > 1 and args[1] == "main" else here
        n = self.schedule.move_department(name, target)
        await update.message.reply_text(f"Отдел {name}: {n} заданий теперь пишут {'в личный чат' if target == main else 'сюда'}.")

    async def cmd_bgreports(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/bgreports — background task reports always come to this topic; /bgreports off — back to the chat they were started in."""
        if not self._allowed(update):
            return
        settings = self.store.load_settings()
        if context.args and context.args[0] == "off":
            settings.pop("background_chat", None)
            text = "Отчёты фоновых задач снова приходят туда, откуда задача запущена."
        else:
            settings["background_chat"] = self._cid(update)
            text = "Отчёты всех фоновых задач теперь приходят сюда."
        self.store.save_settings(settings)
        await update.message.reply_text(text)

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        self.generation[chat_id] += 1
        task = self.running.get(chat_id)
        if task and not task.done():
            task.cancel()  # the turn's own message turns into "🛑 Stopped."
        else:
            await update.message.reply_text("Nothing is running.")
