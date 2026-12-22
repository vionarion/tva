"""Telegram front-end: voice/text/files in, agent replies out, the office schedule and command approvals."""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
from pypdf import PdfReader
from telegram.ext import ExtBot
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from .agent import EFFORTS, FALLBACK_MODELS, Agent
from .config import Config, load_config
from .history import History
from .schedule import Schedule, office_dir, overview_ru
from .storage import Store, settings_scope
from .tts import Speaker
from .tools import BACKGROUND_DEPARTMENT, ToolBox
from .transcribe import Transcriber
from .usage import LimitReached, UsageTracker

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4000
APPROVAL_TIMEOUT = 600  # seconds before an unanswered approval counts as "deny"
PROGRESS_EDIT_INTERVAL = 1.5  # seconds between edits of the "Working…" message
PROGRESS_LINES = 12
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Telegram bot API download limit
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_INLINE_IMAGE_BYTES = 5 * 1024 * 1024  # larger images are only saved to disk
MAX_INLINE_PDF_BYTES = 20 * 1024 * 1024
PDF_MIN_CHARS_PER_PAGE = 200  # below this a PDF counts as a scan and goes in as page images
PDF_MAX_TEXT_CHARS = 120_000  # longer text is cut; the rest stays readable from the saved file
ALBUM_WAIT = 2.0  # seconds to collect the photos of one album into a single request
HEALTHY_AFTER = 60  # seconds of uptime after which the running commit counts as good
TICK = 20  # seconds between checks of the schedule
SCRIPT_TIMEOUT = 3600  # seconds a scheduled script may run
MAX_PARALLEL_AGENTS = 2  # department agents running at the same time (each is a Codex or Claude Code process)
REPORT_LIMIT = 3500  # characters of script output sent to Telegram
STOP_GRACE = 30  # seconds running turns get to finish on a restart (systemd kills after 90)
RESTART_WAIT = 3600  # seconds a self-update restart waits for running jobs before it goes ahead anyway
APP_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = APP_DIR.parent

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


def _pdf_text(path: Path) -> str | None:
    """Text layer of a PDF, or None for scans and unreadable files (those go in as page images)."""
    try:
        pages = PdfReader(path).pages
        texts = [(p.extract_text() or "").strip() for p in pages]
    except Exception as e:
        log.info("No PDF text from %s: %s", path.name, e)
        return None
    total = sum(len(t) for t in texts)
    if not pages or total < PDF_MIN_CHARS_PER_PAGE * len(pages):
        return None
    text = "\n\n".join(f"--- page {i} ---\n{t}" for i, t in enumerate(texts, 1))
    if len(text) > PDF_MAX_TEXT_CHARS:
        text = text[:PDF_MAX_TEXT_CHARS] + "\n[... text cut, read the rest from the file]"
    return f"[Text of {path.name}, {len(pages)} pages]\n{text}"


TOPIC_MUL = 100000  # forum topics: synthetic chat key = chat * TOPIC_MUL - thread, decoded again on send


PRIVATE_TOPIC_BASE = 10**18  # private chats with topics: key = BASE + chat*MUL + thread


def topic_key(chat_id: int, thread_id: int | None) -> int:
    """One conversation per forum topic (groups and private chats with topics)."""
    if not thread_id:
        return chat_id
    if chat_id < 0:
        return chat_id * TOPIC_MUL - thread_id
    return PRIVATE_TOPIC_BASE + chat_id * TOPIC_MUL + thread_id


def split_topic_key(key: int) -> tuple[int, int | None]:
    if key >= PRIVATE_TOPIC_BASE:
        return divmod(key - PRIVATE_TOPIC_BASE, TOPIC_MUL)
    if abs(key) < 10**15:
        return key, None
    thread = (-key) % TOPIC_MUL
    return (key + thread) // TOPIC_MUL, thread


class TopicBot(ExtBot):
    """Bot that turns a topic key back into (chat, message_thread_id) for every API call."""

    async def _post(self, endpoint, data=None, **kwargs):
        if data and isinstance(data.get("chat_id"), int):
            chat, thread = split_topic_key(data["chat_id"])
            if thread:
                data = {**data, "chat_id": chat, "message_thread_id": thread}
        return await super()._post(endpoint, data, **kwargs)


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


class VoiceAgentBot:
    def __init__(self, config: Config):
        self.config = config
        self.store = Store(config.data_dir)
        self.office = office_dir()
        self.schedule = Schedule(self.office / "schedule.db", config.tz)
        self.transcriber = Transcriber(
            config.whisper_model, config.whisper_language, config.data_dir / "whisper-models",
            groq_api_key=config.groq_api_key,
        )
        # Load and apply user's language preference
        user_lang = self._get_language()
        if user_lang != config.whisper_language:
            self.transcriber.set_language(user_lang)
        self.system_language = user_lang
        self.speaker = Speaker(config.data_dir / "tts-voices")
        self._speech_tasks: set[asyncio.Task] = set()
        self.history = History(config.data_dir, config.tz, self.store)
        self.toolbox = ToolBox(
            store=self.store,
            workspace=config.workspace_dir,
            tz=config.tz,
            schedule=self.schedule,
            history=self.history,
        )
        self.usage = UsageTracker(config.data_dir, config.tz)
        self.agent = Agent(config, self.store, self.toolbox, self.usage)
        self.approvals: dict[str, asyncio.Future] = {}
        self.kimi_login_chats: set[int] = set()
        self.grok_login_chats: set[int] = set()
        self.deepseek_login_procs: dict[int, asyncio.subprocess.Process] = {}
        self.deepseek_login_timeouts: dict[int, asyncio.Task] = {}
        self.chat_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.running: dict[int, asyncio.Task] = {}
        # Bumped by /stop: queued turns from before the bump are dropped.
        self.generation: defaultdict[int, int] = defaultdict(int)
        self.albums: dict[str, list[Message]] = {}
        self.active_jobs: dict[str, asyncio.Task] = {}  # scheduled task id -> its running job
        self.agent_slots = asyncio.Semaphore(MAX_PARALLEL_AGENTS)
        self.stopping = False  # set on SIGTERM: no new turns, running ones get STOP_GRACE
        self.restart_wanted: tuple[int, float] | None = None  # (chat, since): self-update waiting for jobs
        self.agent.defer_restart = self._defer_restart

        # concurrent_updates lets approval button taps arrive while an agent turn is running.
        self.application: Application = (
            ApplicationBuilder()
            .bot(TopicBot(config.telegram_token))
            .concurrent_updates(True)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        app = self.application

        async def scope_settings(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
            # Commands such as /model change the settings of the topic they are sent in.
            if isinstance(update, Update) and update.effective_chat and update.effective_message:
                key = self._cid(update)
                settings_scope.set(key if split_topic_key(key)[1] else None)

        app.add_handler(TypeHandler(Update, scope_settings, block=True), group=-1)
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("new", self.cmd_new))
        app.add_handler(CommandHandler("stop", self.cmd_stop))
        app.add_handler(CommandHandler("duty", self.cmd_duty))
        app.add_handler(CommandHandler("bgreports", self.cmd_bgreports))
        app.add_handler(CommandHandler("provider", self.cmd_provider))
        app.add_handler(CommandHandler("kimi_login", self.cmd_kimi_login))
        app.add_handler(CommandHandler("grok_login", self.cmd_grok_login))
        app.add_handler(CommandHandler("deepseek_login", self.cmd_deepseek_login))
        app.add_handler(CommandHandler("deepseek_login_done", self.cmd_deepseek_login_done))
        app.add_handler(CommandHandler("account", self.cmd_account))
        app.add_handler(CommandHandler("model", self.cmd_model))
        app.add_handler(CommandHandler("effort", self.cmd_effort))
        app.add_handler(CommandHandler("fallback", self.cmd_fallback))
        app.add_handler(CommandHandler("language", self.cmd_language))
        app.add_handler(CommandHandler("voice", self.cmd_voice))
        app.add_handler(CommandHandler("usage", self.cmd_usage))
        app.add_handler(CommandHandler(["todo", "dolg"], self.cmd_todo))
        app.add_handler(CommandHandler("ideas", self.cmd_ideas))
        app.add_handler(CommandHandler("wishlist", self.cmd_wishlist))
        app.add_handler(CommandHandler("memory", self.cmd_memory))
        app.add_handler(CommandHandler(["schedule", "reminders"], self.cmd_schedule))
        app.add_handler(CallbackQueryHandler(self.on_approval, pattern=r"^(ok|no):"))
        app.add_handler(CallbackQueryHandler(self.on_setting, pattern=r"^(provider|model|effort|fallback|language|account|voice):"))
        app.add_handler(CallbackQueryHandler(self.on_schedule_button, pattern=r"^sch:"))
        app.add_handler(CallbackQueryHandler(self.on_done_button, pattern=r"^idx:"))
        app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE, self.on_voice))
        app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, self.on_file))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        app.add_error_handler(self.on_error)

    # ---------- helpers ----------
    def _cid(self, update: Update) -> int:
        msg = update.effective_message
        thread = msg.message_thread_id if msg is not None and (msg.is_topic_message or msg.chat.type == "private") else None
        return topic_key(update.effective_chat.id, thread)

    def _login_marker(self, provider: str) -> Path:
        return self.config.data_dir / f"login-done-{provider}"

    def _allowed(self, update: Update) -> bool:
        user = update.effective_user
        return user is not None and user.id in self.config.allowed_user_ids

    def _get_language(self) -> str:
        """Get current user language setting (en/ru), default to en."""
        try:
            lang_file = self.config.data_dir / "user-language.json"
            if lang_file.exists():
                data = json.loads(lang_file.read_text())
                return data.get("language", "en")
        except Exception as e:
            log.warning("Failed to read language setting: %s", e)
        return "en"

    def _voice_on(self) -> bool:
        """Spoken replies are on unless the user switched them off."""
        try:
            return json.loads((self.config.data_dir / "user-voice.json").read_text()).get("enabled", True)
        except Exception:
            return True

    def _set_voice(self, enabled: bool) -> None:
        try:
            (self.config.data_dir / "user-voice.json").write_text(json.dumps({"enabled": enabled}))
        except Exception as e:
            log.warning("Failed to save voice setting: %s", e)

    def speak_later(self, chat_id: int, text: str) -> None:
        """Send a spoken copy of the reply without delaying the text."""
        if not self._voice_on():
            return
        task = asyncio.create_task(self._speak(chat_id, text))
        self._speech_tasks.add(task)
        task.add_done_callback(self._speech_tasks.discard)

    async def _speak(self, chat_id: int, text: str) -> None:
        try:
            audio = await self.speaker.synthesize(text)
            if audio:
                await self.application.bot.send_voice(chat_id, io.BytesIO(audio))
        except Exception as e:
            log.warning("Spoken reply failed: %s", e)

    def _set_language(self, language: str) -> None:
        """Save user language setting and update transcriber + agent."""
        if language not in ("en", "ru"):
            return
        try:
            lang_file = self.config.data_dir / "user-language.json"
            lang_file.write_text(json.dumps({"language": language}))
        except Exception as e:
            log.warning("Failed to save language setting: %s", e)
            return
        # Update transcriber language
        self.transcriber.set_language(language)
        # Store system language preference
        self.system_language = language

    async def send(self, chat_id: int, text: str) -> None:
        text = text or "(empty)"
        for i in range(0, len(text), TELEGRAM_LIMIT):
            await self.application.bot.send_message(chat_id, text[i : i + TELEGRAM_LIMIT])

    def _in_quiet_hours(self) -> bool:
        qh = self.config.quiet_hours
        if not qh:
            return False
        start, end = qh
        now = datetime.now(self.config.tz).time()
        if start <= end:
            return start <= now < end
        return now >= start or now < end

    async def notify_quiet(self, chat_id: int, text: str) -> None:
        """Proactive messages (schedule/department reports): queued during quiet hours, sent otherwise."""
        if not self._in_quiet_hours():
            await self.send(chat_id, text)
            return
        path = self.config.data_dir / "quiet_queue.json"
        data = {}
        if path.is_file():
            with contextlib.suppress(Exception):
                data = json.loads(path.read_text())
        data.setdefault(str(chat_id), []).append(text)
        path.write_text(json.dumps(data))

    async def _flush_quiet_queue(self) -> None:
        path = self.config.data_dir / "quiet_queue.json"
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text())
        except Exception:
            data = {}
        path.unlink(missing_ok=True)
        for chat_id, texts in data.items():
            if not texts:
                continue
            with contextlib.suppress(TelegramError):
                await self.send(int(chat_id), "\n\n".join(texts))

    async def _keep_typing(self, chat_id: int) -> None:
        while True:
            try:
                await self.application.bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception:
                pass
            await asyncio.sleep(4)

    async def run_turn(
        self,
        chat_id: int,
        text: str,
        *,
        voice: bool,
        attachments: list[dict] | None = None,
        message: Message | None = None,
        attempt: int = 0,
        provider: str | None = None,
    ) -> None:
        settings_scope.set(chat_id if split_topic_key(chat_id)[1] else None)
        generation = self.generation[chat_id]
        io = TelegramIO(self, chat_id, message)
        await io.react("👀")  # seen; stays like this while queued behind another turn
        async with self.chat_locks[chat_id]:  # one turn at a time per chat; others queue
            if self.generation[chat_id] != generation:
                await io.react("🤷")
                return  # dropped by /stop while waiting in the queue
            if self.stopping:
                await io.finish("🔄 I'm restarting; send this again in a minute.")
                await io.react("🤷")
                return
            await io.react("🤔")
            provider = provider or self.agent.provider
            self.store.save_pending(
                chat_id, text, self.agent.session_id(chat_id, provider), attempt, provider=provider,
            )
            typing = asyncio.create_task(self._keep_typing(chat_id))
            task = asyncio.create_task(
                self.agent.handle(
                    chat_id, text, io, voice=voice, attachments=attachments, provider=provider, language=self.system_language,
                )
            )
            self.running[chat_id] = task
            try:
                reply = await task
                outcome = "😢" if reply.startswith("⚠️") else "👍"
            except asyncio.CancelledError:
                if not task.cancelled() or asyncio.current_task().cancelling():
                    raise  # the bot itself is shutting down
                reply, outcome = "🛑 Stopped.", "🤷"
                if self.stopping:
                    reply = "🔄 Перезапускаюсь; доделаю это сразу после перезапуска."
            except LimitReached as e:
                reply, outcome = f"⏳ {e}", "😴"
            except Exception:
                log.exception("Agent turn failed")
                reply, outcome = (
                    f"⚠️ {self.agent.provider_label} не завершил запрос. "
                    "Для переключения провайдера используй /provider.", "😢",
                )
            finally:
                typing.cancel()
                self.running.pop(chat_id, None)
                if not self.stopping:  # a turn cut off by a restart stays pending, to be resumed
                    self.store.clear_pending()
            self.history.log(chat_id, "user", "chat", text)
            self.history.log(chat_id, "assistant", "chat", reply)
            await io.finish(reply)
            await io.react(outcome)

    # ---------- handlers ----------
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

    async def cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        await self._choose(update, "model", self.agent.model_options(), self.agent.model)

    async def cmd_provider(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        options = self.agent.available_providers()
        buttons = [
            [InlineKeyboardButton(
                ("✅ " if provider == self.agent.provider else "") + self.agent.provider_label_for(provider),
                callback_data=f"provider:{provider}",
            )]
            for provider in options
        ]
        text = f"Сейчас: {self.agent.provider_label}. Сессии и история у каждого провайдера отдельные."
        if "openrouter" in options:
            text += " OpenRouter — ручной платный резерв; он использует баланс API только после выбора. Автопереключения нет."
        if "kimi" in options:
            text += " Для первого входа выполни /kimi_login. Перед первым запросом проверь, что Extra Usage выключен в аккаунте Kimi: иначе после исчерпания подписочной квоты возможна доплата."
        if "grok" in options:
            text += " Grok Build работает по подписке SuperGrok; для первого входа выполни /grok_login."
        if "deepseek_harness" in options:
            text += " DeepSeek Harness использует вход в аккаунт DeepSeek, без API-ключа; для первого входа выполни /deepseek_login."
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons))

    async def cmd_deepseek_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        binary = self.agent.deepseek_harness_cli()
        if not binary:
            await update.message.reply_text("DeepSeek Harness пока не установлен на сервере.")
            return
        existing = self.deepseek_login_procs.get(chat_id)
        if existing and existing.returncode is None:
            await update.message.reply_text("Вход уже запущен. Закончи авторизацию или используй /deepseek_login_done.")
            return

        env = {
            "HOME": str(Path.home()),
            "PATH": f"{Path(binary).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
            "USER": os.environ.get("USER", "claude"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TERM": "dumb",
            "DSH_HOME": str(self.agent.deepseek_harness_home()),
        }
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                binary, "--profile", "web", "--no-open", "--port", "3091",
                cwd=str(self.config.workspace_dir), env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            deadline = time.monotonic() + 25
            login_url = None
            while time.monotonic() < deadline:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=max(0.1, deadline - time.monotonic())
                )
                if not line:
                    break
                match = re.search(rb"https?://127\.0\.0\.1:3091/\?token=[A-Za-z0-9_-]+", line)
                if match:
                    login_url = match.group(0).decode("ascii")
                    break
            if not login_url:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                await update.message.reply_text("Не удалось запустить окно входа. Попробуй /deepseek_login ещё раз позже.")
                return

            self.deepseek_login_procs[chat_id] = proc
            self.deepseek_login_timeouts[chat_id] = asyncio.create_task(
                self._expire_deepseek_login(chat_id, proc)
            )
            await update.message.reply_text(
                "Окно входа открыто на 15 минут. На компьютере создай SSH-туннель к серверу "
                "(подставь свой обычный адрес подключения):\n"
                "ssh -L 3091:127.0.0.1:3091 <адрес сервера>\n\n"
                "Пока туннель подключён, открой в браузере эту личную ссылку и войди в аккаунт DeepSeek:\n"
                f"{login_url}\n\n"
                "После успешного входа напиши /deepseek_login_done. Ссылку никому не пересылай."
            )
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            await update.message.reply_text("Окно входа не запустилось вовремя. Попробуй ещё раз позже.")
        except Exception as exc:
            log.warning("DeepSeek Harness login did not start (%s)", type(exc).__name__)
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            await update.message.reply_text("Не удалось запустить вход DeepSeek. Попробуй позже.")

    async def _expire_deepseek_login(
        self, chat_id: int, proc: asyncio.subprocess.Process,
    ) -> None:
        await asyncio.sleep(900)
        if self.deepseek_login_procs.get(chat_id) is not proc:
            return
        await self._stop_deepseek_login(chat_id)
        try:
            await self.application.bot.send_message(chat_id, "Окно входа DeepSeek закрыто по таймеру.")
        except Exception:
            log.info("Could not send DeepSeek login timeout notice")

    async def _stop_deepseek_login(self, chat_id: int) -> None:
        task = self.deepseek_login_timeouts.pop(chat_id, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        proc = self.deepseek_login_procs.pop(chat_id, None)
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def cmd_deepseek_login_done(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        if chat_id not in self.deepseek_login_procs:
            await update.message.reply_text("Окно входа сейчас не запущено.")
            return
        await self._stop_deepseek_login(chat_id)
        self._login_marker("deepseek_harness").touch()
        await update.message.reply_text("Окно закрыто, DeepSeek Harness уже выбран.")

    async def cmd_grok_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        binary = self.agent.grok_cli()
        if not binary:
            await update.message.reply_text("Grok Build пока не установлен на сервере.")
            return
        if chat_id in self.grok_login_chats:
            await update.message.reply_text("Вход Grok уже запущен; проверь предыдущее сообщение со ссылкой.")
            return

        self.grok_login_chats.add(chat_id)
        proc = None
        try:
            env = {
                "HOME": str(Path.home()),
                "PATH": f"{Path(binary).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
                "USER": os.environ.get("USER", "claude"),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "TERM": "dumb",
            }
            proc = await asyncio.create_subprocess_exec(
                binary, "login", "--device-auth",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            url = None
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not url:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line.decode(errors="replace"))
                candidate = re.search(r"https://[^\s<>\"']+", text)
                if candidate:
                    from urllib.parse import urlsplit
                    parts = urlsplit(candidate.group(0).rstrip(".,)"))
                    host = parts.hostname or ""
                    if host == "x.ai" or host.endswith((".x.ai", ".grok.com")) or host == "grok.com":
                        url = parts.geturl()

            if not url:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                await update.message.reply_text("Не удалось получить ссылку для входа Grok. Попробуй /grok_login ещё раз чуть позже.")
                return

            await update.message.reply_text(
                f"Открой ссылку, войди в свой аккаунт X/Grok и подтверди код (он уже в ссылке):\n{url}\n\nПосле подтверждения я сообщу, когда вход завершится."
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=600)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                await update.message.reply_text("Вход не завершён за 10 минут. Когда будешь готов, запусти /grok_login ещё раз.")
                return
            if proc.returncode == 0:
                self._login_marker("grok").touch()
                await update.message.reply_text("✅ Grok Build подключён по подписке и уже выбран.")
            else:
                await update.message.reply_text("Вход Grok не завершился. Можно повторить его командой /grok_login.")
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            raise
        except Exception as exc:
            log.warning("Grok subscription login did not complete (%s)", type(exc).__name__)
            await update.message.reply_text("Не удалось начать вход Grok. Попробуй /grok_login позже.")
        finally:
            self.grok_login_chats.discard(chat_id)

    async def cmd_kimi_login(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        binary = self.agent.kimi_cli()
        if not binary:
            await update.message.reply_text("Kimi Code пока не установлен на сервере.")
            return
        if chat_id in self.kimi_login_chats:
            await update.message.reply_text("Вход Kimi уже запущен; проверь предыдущее сообщение со ссылкой.")
            return

        self.kimi_login_chats.add(chat_id)
        proc = None
        try:
            await update.message.reply_text(
                "Запускаю вход Kimi Code по подписке, без API-ключа. Перед первым запросом отключи Extra Usage в аккаунте Kimi: если он включён, после исчерпания подписочной квоты могут списываться дополнительные деньги."
            )
            env = {
                "HOME": str(Path.home()),
                "PATH": f"{Path(binary).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
                "USER": os.environ.get("USER", "claude"),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "TERM": "dumb",
            }
            proc = await asyncio.create_subprocess_exec(
                binary, "login", "--region", "global",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            url = code = None
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                text = re.sub(r"\x1b\[[0-9;]*m", "", line.decode(errors="replace"))
                if not url:
                    candidate = re.search(r"https://[^\s<>\"']+", text)
                    if candidate:
                        from urllib.parse import parse_qs, urlsplit
                        parts = urlsplit(candidate.group(0).rstrip(".,)"))
                        host = parts.hostname or ""
                        if host in {"kimi.ai", "kimi.com"} or host.endswith((".kimi.ai", ".kimi.com")):
                            url = parts.geturl()
                            query_code = parse_qs(parts.query).get("user_code") or parse_qs(parts.query).get("code")
                            if query_code and re.fullmatch(r"[A-Z0-9-]{4,}", query_code[0], re.IGNORECASE):
                                code = query_code[0]
                if not code:
                    match = re.search(r"(?:user\s*code|verification\s*code|code)\s*[:：]\s*([A-Z0-9-]{4,})", text, re.IGNORECASE)
                    if match:
                        code = match.group(1)
                if url and code:
                    break

            if not url or not code:
                if proc.returncode is None:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5)
                await update.message.reply_text("Не удалось получить ссылку для входа Kimi. Попробуй /kimi_login ещё раз чуть позже.")
                return

            await update.message.reply_text(
                f"Открой ссылку и введи одноразовый код, чтобы подтвердить вход в свой Kimi Code по подписке:\n{url}\nКод: {code}\n\nПосле подтверждения я сообщу, когда вход завершится."
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=600)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                await update.message.reply_text("Вход не завершён за 10 минут. Когда будешь готов, запусти /kimi_login ещё раз.")
                return
            if proc.returncode == 0:
                self._login_marker("kimi").touch()
                await update.message.reply_text("✅ Kimi Code подключён по подписке и уже выбран.")
            else:
                await update.message.reply_text("Вход Kimi не завершился. Можно повторить его командой /kimi_login.")
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.terminate()
                await asyncio.gather(proc.wait(), return_exceptions=True)
            raise
        except Exception as exc:
            log.warning("Kimi subscription login did not complete (%s)", type(exc).__name__)
            await update.message.reply_text("Не удалось начать вход Kimi. Попробуй /kimi_login позже.")
        finally:
            self.kimi_login_chats.discard(chat_id)
            if proc and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def cmd_effort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        await self._choose(update, "effort", EFFORTS, self.agent.effort)

    async def cmd_fallback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        if not self.config.openrouter_api_key:
            await update.message.reply_text("No OPENROUTER_API_KEY in .env: the backup mode is off.")
            return
        await self._choose(update, "fallback", FALLBACK_MODELS, self.agent.fallback_model or "")

    async def cmd_account(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        accounts = list(self.config.claude_tokens)
        if len(accounts) < 2:
            await update.message.reply_text("Второй аккаунт Claude не задан: добавь CLAUDE_CODE_OAUTH_TOKEN_2 в .env.")
            return
        await self._choose(update, "account", accounts, self.agent.claude_account)

    async def cmd_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        await self._choose(update, "voice", ["on", "off"], "on" if self._voice_on() else "off")

    async def cmd_language(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        await self._choose(update, "language", ["en", "ru"], self._get_language())

    async def _choose(self, update: Update, key: str, options: list[str], current: str) -> None:
        buttons = [
            [InlineKeyboardButton(("✅ " if o == current else "") + o, callback_data=f"{key}:{o}")]
            for o in options
        ]
        await update.message.reply_text(f"Current {key}: {current}", reply_markup=InlineKeyboardMarkup(buttons))

    async def on_setting(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not self._allowed(update):
            await query.answer("Not authorized")
            return
        key, value = query.data.split(":", 1)
        if key == "provider":
            if value not in self.agent.available_providers():
                await query.answer("Provider is not available")
                return
            self.agent.set_option("provider", value)
            await query.answer("Saved")
            label = self.agent.provider_label_for(value)
            notice = " Запросы расходуют баланс API; автопереключения нет." if value == "openrouter" else ""
            if value == "kimi":
                notice = " Вход: /kimi_login. Отключи Extra Usage в аккаунте Kimi, иначе сверх подписочной квоты возможна доплата."
            if value == "grok":
                notice = " Для входа в аккаунт запусти /grok_login."
            if value == "deepseek_harness":
                notice = " Для входа в аккаунт запусти /deepseek_login."
            login = {"kimi": self.cmd_kimi_login, "grok": self.cmd_grok_login, "deepseek_harness": self.cmd_deepseek_login}.get(value)
            needs_login = login is not None and not self._login_marker(value).exists()
            if needs_login:
                notice = " Входа ещё не было, запускаю вход."
            await query.edit_message_text(f"✅ Провайдер: {label}. Его предыдущая сессия сохранена.{notice}")
            if needs_login:
                shim = SimpleNamespace(
                    message=query.message, effective_message=query.message,
                    effective_chat=update.effective_chat, effective_user=update.effective_user,
                )
                await login(shim, context)
            return
        if key == "account":
            if value not in self.config.claude_tokens:
                await query.answer("Unknown account")
                return
            self.agent.set_claude_account(value)
            await query.answer("Saved")
            await query.edit_message_text(f"✅ Аккаунт Claude: {value}. Новые запросы идут через него; текущая беседа продолжается.")
            return
        if key == "voice":
            if value not in ("on", "off"):
                await query.answer("Unknown option")
                return
            self._set_voice(value == "on")
            await query.answer("Saved")
            await query.edit_message_text("🔊 Spoken replies are on: text first, then a voice message." if value == "on" else "🔇 Spoken replies are off.")
            return
        if key == "language":
            if value not in ("en", "ru"):
                await query.answer("Unknown language")
                return
            self._set_language(value)
            await query.answer("Saved")
            lang_name = "English" if value == "en" else "Русский"
            await query.edit_message_text(f"✅ Language set to {lang_name}\nVoice input and responses will be in {value.upper()}")
            return
        choices = {
            "model": self.agent.model_options(),
            "effort": EFFORTS,
            "fallback": FALLBACK_MODELS,
        }
        if key not in choices or value not in choices[key]:
            await query.answer("Unknown option")
            return
        self.agent.set_option(key, value)
        await query.answer("Saved")
        await query.edit_message_text(f"✅ {key} set to {value}")

    async def cmd_usage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        # Subscription limits are known only for Claude; other providers show local counts.
        claude = self.agent.provider == "claude"
        live = await self.usage.live_limits(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")) if claude else None
        text = (
            f"{live or self.usage.summary(claude=claude)}\n\n{self.usage.summary_ru()}"
            f"\n\nПровайдер: {self.agent.provider_label} · модель: {self.agent.model} · effort: {self.agent.effort}"
        )
        if claude:
            text += f" · резерв: {self.agent.fallback_model or 'off'}"
        openrouter = await self.usage.openrouter_summary(self.config.openrouter_api_key)
        if openrouter:
            text += f"\n{openrouter}"
        await self.send(self._cid(update), text)

    async def cmd_memory(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        chat_id = self._cid(update)
        memory = self.store.load_memory()
        if not memory:
            await self.send(chat_id, "Память пустая.")
            return
        # short Russian list in the chat, the full notes as a file
        digest = await self._memory_digest(memory)
        lines = []
        for key, value in memory.items():
            if key in digest:
                lines.append(f"• {digest[key]}")
            else:
                first = value if len(value) <= 80 else value[:77].rstrip() + "…"
                lines.append(f"• {key.replace('_', ' ')} — {first}")
        text = (
            f"🧠 Долгая память: {len(memory)} записей. Это то, что я помню между разговорами "
            "и после перезапусков. Попроси «запомни …» или «забудь …», чтобы поменять.\n\n" + "\n".join(lines)
        )
        await self.send(chat_id, text)
        full = "\n\n".join(f"## {k}\n{v}" for k, v in memory.items())
        await self.application.bot.send_document(
            chat_id, full.encode("utf-8"), filename=f"memory-{datetime.now(self.config.tz):%Y-%m-%d}.md",
            caption="Полная память файлом",
        )

    async def _memory_digest(self, memory: dict[str, str]) -> dict[str, str]:
        """One plain-Russian line per memory note, cached until a note changes.

        With Claude selected and a subscription token, Haiku writes the lines; otherwise the note is shortened."""
        cache_path = self.config.data_dir / "memory_digest.json"
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            cache = {}
        sig = lambda v: hashlib.sha1(v.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]  # noqa: E731
        digest = {k: c["line"] for k, c in cache.items() if k in memory and c.get("sig") == sig(memory[k])}
        missing = {k: v for k, v in memory.items() if k not in digest}
        token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
        lines = {}
        if missing and token and self.agent.provider == "claude":
            lines = await self._haiku_digest(missing, token)
        for key, value in missing.items():
            line = lines.get(key)
            if not isinstance(line, str) or not line.strip():
                line = " ".join(value.split())
                if len(line) > 90:
                    line = line[:87].rstrip() + "…"
            digest[key] = line.strip()
            cache[key] = {"sig": sig(value), "line": digest[key]}
        cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        return digest

    async def _haiku_digest(self, missing: dict[str, str], token: str) -> dict:
        prompt = (
            "Для каждой записи памяти напиши одну строку по-русски для человека без технических знаний: "
            "«Тема — суть», до 90 символов, обращение на «ты», точно по фактам записи, без команд, путей, ключей и id. "
            "Ответь только JSON-объектом {ключ: строка}.\n\n" + json.dumps(missing, ensure_ascii=False)
        )
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                r = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
                             "anthropic-version": "2023-06-01"},
                    json={"model": "claude-haiku-5-5", "max_tokens": 8000,
                          "system": "You are Claude Code, Anthropic's official CLI for Claude.",
                          "messages": [{"role": "user", "content": prompt}]},
                )
                r.raise_for_status()
            answer = r.json()["content"][0]["text"]
            return json.loads(answer[answer.index("{"): answer.rindex("}") + 1])
        except Exception:
            log.exception("Could not summarize the memory")
            return {}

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

    async def on_done_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not self._allowed(update):
            await query.answer("Not authorized")
            return
        parts = query.data.split(":")
        action, kind = parts[1], parts[2]
        stem = parts[3] if action in ("c", "d") else None
        note = None
        if stem and not re.fullmatch(r"[\w-]+", stem) or stem and not (self.office / "ideas" / f"{stem}.md").exists():
            stem = None
        elif action == "d":
            first = self._idea_done(stem, kind, int(parts[4]), parts[5])
            note = f"Сделано: {first[:150]}" if first else "Список изменился, обновил"
        text, keyboard = self._done_view(kind, stem)
        await query.answer(note)
        with contextlib.suppress(BadRequest):  # "message is not modified"
            await query.edit_message_text(text, reply_markup=keyboard)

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

    async def on_schedule_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not self._allowed(update):
            await query.answer("Not authorized")
            return
        chat_id = self._cid(update)
        parts = query.data.split(":")
        view, note = parts[1], None
        if view in ("t", "r"):
            task = self.schedule.get(parts[2])
            if task is None or task["chat_id"] != chat_id:
                await query.answer("Задачи уже нет")
            elif view == "t":
                self.schedule.set_enabled(task["id"], not task["enabled"])
                note = "Выключено" if task["enabled"] else "Включено"
            else:
                self.schedule.run_now(task["id"])
                note = "Запущу в течение минуты"
            view = "manage"
        text, keyboard = self._schedule_view(chat_id, view)
        await query.answer(note)
        with contextlib.suppress(BadRequest):  # "message is not modified"
            await query.edit_message_text(text[:TELEGRAM_LIMIT], reply_markup=keyboard)

    async def on_approval(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not self._allowed(update):
            await query.answer("Not authorized")
            return
        action, approval_id = query.data.split(":", 1)
        future = self.approvals.get(approval_id)
        if future is None or future.done():
            with contextlib.suppress(BadRequest):  # taps on buttons from before a restart are too old to answer
                await query.answer("Expired")
            return
        approved = action == "ok"
        future.set_result(approved)
        await query.answer("Running" if approved else "Denied")
        await query.edit_message_text(f"{query.message.text}\n\n{'✅ approved' if approved else '❌ denied'}")

    async def on_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {update.effective_user.id}.")
            return
        msg = update.message
        media = msg.voice or msg.audio or msg.video_note
        chat_id = self._cid(update)
        await context.bot.send_chat_action(chat_id, ChatAction.TYPING)

        with tempfile.TemporaryDirectory() as tmp:
            # Groq picks the format from the file extension; Telegram voice notes are Ogg Opus.
            mime = getattr(media, "mime_type", None)
            suffix = ".mp4" if msg.video_note else {
                "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
                "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac",
            }.get(mime, ".ogg")
            path = Path(tmp) / f"audio{suffix}"
            # Big forwarded recordings sometimes break mid-download; retry before giving up.
            for attempt in range(3):
                try:
                    tg_file = await media.get_file()
                    await tg_file.download_to_drive(path)
                    break
                except NetworkError:
                    if attempt == 2:
                        log.warning("audio download failed 3 times", exc_info=True)
                        await msg.reply_text("⚠️ Не смог скачать аудио из Telegram (обрыв связи). Пришли ещё раз.")
                        return
                    await asyncio.sleep(3 * (attempt + 1))
            text = await self.transcriber.transcribe(path)

        if not text:
            await msg.reply_text("🤷 I couldn't hear anything in that audio.")
            return
        if msg.caption:
            text = f"{msg.caption}\n{text}"
        await self.run_turn(chat_id, text, voice=True, message=msg)

    async def on_file(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {update.effective_user.id}.")
            return
        msg = update.message
        if msg.media_group_id:
            # An album arrives as separate messages; collect them into one request.
            batch = self.albums.setdefault(msg.media_group_id, [])
            batch.append(msg)
            if len(batch) > 1:
                return
            await asyncio.sleep(ALBUM_WAIT)
            messages = self.albums.pop(msg.media_group_id)
        else:
            messages = [msg]

        attachments, notes = [], []
        for m in messages:
            try:
                block, note = await self._save_incoming(m)
            except ValueError as e:
                await m.reply_text(f"⚠️ {e}")
                continue
            notes.append(note)
            if block:
                attachments.append(block)
        if not notes:
            return
        caption = "\n".join(m.caption for m in messages if m.caption)
        text = (caption + "\n" if caption else "") + "\n".join(notes)
        await self.run_turn(
            self._cid(update), text, voice=False, attachments=attachments, message=messages[0]
        )

    async def _save_incoming(self, msg: Message) -> tuple[dict | None, str]:
        """Download a photo/document into workspace/inbox; return (content block, note for the agent)."""
        if msg.photo:
            media, name, mime = msg.photo[-1], f"photo_{msg.message_id}.jpg", "image/jpeg"
        else:
            media = msg.document
            name = msg.document.file_name or f"file_{msg.message_id}"
            mime = msg.document.mime_type or "application/octet-stream"
        if (media.file_size or 0) > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"{name} is over Telegram's 20 MB bot download limit.")

        inbox = self.config.workspace_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.\-]+", "_", Path(name).name)
        path = inbox / f"{datetime.now(self.config.tz):%Y%m%d-%H%M%S}_{safe}"
        await (await media.get_file()).download_to_drive(path)
        size = path.stat().st_size
        note = f"[The user sent a file, saved at {path} ({mime}, {size} bytes)]"

        if mime == "application/pdf":
            text = await asyncio.to_thread(_pdf_text, path)
            if text:
                note += (
                    "\n[PDF text layer only, pages are not attached; to see layout, charts or images,"
                    " Read the file with the pages parameter]"
                )
                return {"type": "text", "text": text}, note

        data = None
        if (mime in IMAGE_TYPES and size <= MAX_INLINE_IMAGE_BYTES) or (
            mime == "application/pdf" and size <= MAX_INLINE_PDF_BYTES
        ):
            data = base64.standard_b64encode(path.read_bytes()).decode()
        if data and mime in IMAGE_TYPES:
            return {
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": data, "path": str(path)},
            }, note
        if data:
            return {"type": "document", "source": {"type": "base64", "media_type": mime, "data": data}}, note
        return None, note

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            await update.message.reply_text(f"Not authorized. Your Telegram user id is {update.effective_user.id}.")
            return
        await self.run_turn(self._cid(update), update.message.text, voice=False, message=update.message)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Unhandled error", exc_info=context.error)
        if isinstance(update, Update) and update.effective_chat and self._allowed(update):
            try:
                await self.send(self._cid(update), "⚠️ Не получилось обработать запрос. Я записал причину для разбора.")
            except Exception:
                pass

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

    def _defer_restart(self, chat_id: int) -> str | None:
        """A self-update restart while background or scheduled jobs run waits until they finish."""
        if not self.active_jobs:
            return None
        self.restart_wanted = (chat_id, time.time())
        return (f"Not restarting right now: {len(self.active_jobs)} background/scheduled jobs are running. "
                f"The restart is queued: the bot restarts by itself once they finish (at most "
                f"{RESTART_WAIT // 60} min) and then reports the result. Tell the user; do not retry the restart.")

    async def _restart_if_idle(self) -> None:
        if not self.restart_wanted or self.stopping:
            return
        chat_id, since = self.restart_wanted
        if (self.active_jobs or self.running) and time.time() - since < RESTART_WAIT:
            return
        self.restart_wanted = None
        log.info("Running the deferred restart")
        provider = self.agent.provider
        self.store.save_pending(
            chat_id, "Обновление бота", self.agent.session_id(chat_id, provider), 0, provider=provider,
        )
        self.store.mark_pending_self_update()  # after the restart the agent reports how it went
        proc = await asyncio.create_subprocess_exec(
            "sudo", "/usr/local/sbin/tva-restart",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await proc.communicate()
        if proc.returncode:
            self.store.clear_pending()
            log.error("Deferred self-restart failed (exit code %s): %s", proc.returncode,
                      output.decode(errors="replace")[-REPORT_LIMIT:])
            with contextlib.suppress(TelegramError):
                await self.send(chat_id, "⚠️ Отложенный перезапуск не прошёл проверку. Причину записал в журнал.")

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

    async def _post_init(self, application: Application) -> None:
        try:
            await application.bot.set_my_commands([BotCommand(n, d) for n, d in COMMANDS])
        except Exception as e:
            log.warning("Could not set the command menu: %s", e)
        imported = self.schedule.import_reminders(self.config.data_dir / "reminders.json")
        interrupted = self.schedule.mark_interrupted()
        log.info("Schedule: %d tasks (%d imported from reminders.json, %d runs cut off by the restart)",
                 len(self.schedule.tasks()), imported, interrupted)
        # Tasks missed while the bot was down are due, so they run once on this first tick.
        application.job_queue.run_repeating(self._tick, TICK, first=5)
        # Replaces python-telegram-bot's own handlers, whose shutdown would wait for running turns
        # without limit, e.g. a turn waiting for an approval tap, until systemd kills the bot.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(self._stop_gracefully()))
        application.job_queue.run_once(self._mark_healthy, HEALTHY_AFTER)
        application.job_queue.run_once(self._resume_pending, 2)

    async def _post_shutdown(self, application: Application) -> None:
        for chat_id in list(self.deepseek_login_procs):
            await self._stop_deepseek_login(chat_id)

    async def _resume_pending(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A turn cut off by a restart (crash or self-update) gets one automatic retry."""
        pending = self.store.load_pending()
        self.store.clear_pending()
        if not pending or pending.get("attempt", 0) >= 1:
            return
        chat_id = pending["chat_id"]
        if pending.get("self_update"):
            note = "🔁 Перезапуск после обновления, проверяю результат…"
            prompt = "Перезапуск после обновления прошёл, коротко сообщи пользователю итог."
        else:
            note = "🔁 Бот перезапустился посреди задачи, продолжаю…"
            prompt = ("Бот перезапустился посреди этой задачи. Проверь, что уже сделано, и доделай.\n"
                      f"Исходный запрос пользователя:\n{pending.get('text', '')}")
        with contextlib.suppress(TelegramError):
            await self.send(chat_id, note)
        await self.run_turn(
            chat_id, prompt, voice=False, attempt=pending.get("attempt", 0) + 1,
            provider=pending.get("provider", "codex"),
        )

    async def _stop_gracefully(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        for future in self.approvals.values():  # nobody can tap them in time
            if not future.done():
                future.set_result(False)
        work = [*self.running.values(), *self.active_jobs.values()]
        log.info("Stopping: waiting up to %d s for %d running turns and jobs", STOP_GRACE, len(work))
        if work:
            _, unfinished = await asyncio.wait(work, timeout=STOP_GRACE)
            for task in unfinished:
                task.cancel()
            if unfinished:
                await asyncio.wait(unfinished, timeout=10)
        self.application.stop_running()

    async def _mark_healthy(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Record the running commit as the rollback target (native install only, see native/)."""
        if not (REPO_DIR / ".git").exists():
            return  # Docker image: no git checkout
        try:
            git = ["git", "-C", str(REPO_DIR)]
            dirty = subprocess.run([*git, "status", "--porcelain", "--", str(APP_DIR)],
                                   capture_output=True, text=True, check=True).stdout.strip()
            if dirty:
                return  # running uncommitted code: not something a rollback can return to
            head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
            (self.config.data_dir / "last_good_commit").write_text(head.strip() + "\n")
        except (OSError, subprocess.CalledProcessError) as e:
            log.warning("Could not record the healthy commit: %s", e)

    def run(self) -> None:
        self.application.run_polling(allowed_updates=Update.ALL_TYPES)


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)  # the schedule tick runs every 20 s
    VoiceAgentBot(load_config()).run()


if __name__ == "__main__":
    main()
