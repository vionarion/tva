"""Telegram front-end: voice/text/files in, agent replies out, the office schedule and command approvals."""

import asyncio
import contextlib
import io
import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from telegram import Message, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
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

from .agent import Agent
from .config import Config, load_config
from .constants import MAX_PARALLEL_AGENTS, TELEGRAM_LIMIT
from .handlers.callbacks import CallbacksMixin
from .handlers.commands import CommandsMixin
from .handlers.logins import LoginsMixin
from .handlers.media import MediaMixin
from .handlers.office import OfficeMixin
from .handlers.settings import SettingsMixin
from .handlers.topics import TopicBot, split_topic_key, topic_key
from .handlers.usage_memory import UsageMemoryMixin
from .history import History
from .jobs import JobsMixin
from .lifecycle import LifecycleMixin
from .schedule import Schedule, office_dir
from .storage import Store, atomic_write_json, settings_scope
from .tools import ToolBox
from .transcribe import Transcriber
from .telegram_io import TelegramIO
from .tts import Speaker
from .usage import LimitReached, UsageTracker

log = logging.getLogger(__name__)



class VoiceAgentBot(
    CommandsMixin, SettingsMixin, LoginsMixin, UsageMemoryMixin, OfficeMixin, MediaMixin, CallbacksMixin,
    JobsMixin, LifecycleMixin,
):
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
            atomic_write_json(self.config.data_dir / "user-voice.json", {"enabled": enabled})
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
            atomic_write_json(self.config.data_dir / "user-language.json", {"language": language})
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
        atomic_write_json(path, data)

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

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Unhandled error", exc_info=context.error)
        if isinstance(update, Update) and update.effective_chat and self._allowed(update):
            try:
                await self.send(self._cid(update), "⚠️ Не получилось обработать запрос. Я записал причину для разбора.")
            except Exception:
                pass

    def run(self) -> None:
        self.application.run_polling(allowed_updates=Update.ALL_TYPES)


def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)  # the schedule tick runs every 20 s
    VoiceAgentBot(load_config()).run()


if __name__ == "__main__":
    main()
