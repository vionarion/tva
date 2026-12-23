"""The agent: each Telegram chat keeps a conversation with the selected provider.

Codex runs through its app-server; Claude Code runs through the Agent SDK, signed in with a Claude
subscription token (CLAUDE_CODE_OAUTH_TOKEN), so its turns count against the subscription's usage
limits instead of being billed per token. Other subscription harnesses (Kimi, DeepSeek) speak ACP;
OpenRouter is a manually selected paid backup.
"""

import logging
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from .backends import claude as claude_backend
from .config import Config
from .providers import FALLBACK_MODELS, PROVIDER_LABELS, ZAI_MODELS, spec_for  # noqa: F401 (FALLBACK_MODELS re-exported for bot.py)
from .storage import Store
from .tools import BACKGROUND_DEPARTMENT, ChatIO, ToolBox
from .usage import UsageTracker

log = logging.getLogger(__name__)

EFFORTS = ["low", "medium", "high", "xhigh", "max"]
BACKGROUND_MAX_TURNS = 200  # safety cap against loops; tasks should run to a natural stopping point
# Claude Code conversations:
SESSION_IDLE_HOURS = 3  # a chat pause longer than this starts a new conversation
MODEL_CONTEXT_WINDOW = 200_000  # context window size; not reported per-model by the SDK
AUTO_NEW_THRESHOLD = 0.4  # fraction of the context window after which the chat starts a new conversation
HANDOFF_MESSAGES = 12  # latest messages carried into the new conversation
HANDOFF_MESSAGE_CHARS = 1500


QUESTION_STARTS = (
    "что", "как", "сколько", "почему", "зачем", "когда", "где", "кто", "какой", "какая", "какое",
    "какие", "чем", "расскажи", "объясни", "переведи", "посоветуй",
    "what", "how", "why", "when", "where", "who", "which", "explain", "translate",
)
# Words that mean work on the server or a follow-up to earlier work: those stay on the main model.
WORK_WORDS = re.compile(
    r"сдела|делай|делаем|давай|исправ|почин|настро|установ|напиш|созда|удал|перезапус|запуст|провер|"
    r"добав|измен|обнов|продолж|сервер|бот|код|отдел|расписан|файл|скрипт|"
    r"\b(fix|install|create|delete|restart|run|check|update|server|code|file|script)\b",
    re.IGNORECASE,
)


def _is_simple(text: str) -> bool:
    """A short standalone question that the fast model can answer."""
    text = text.strip()
    if len(text) > 200 or WORK_WORDS.search(text):
        return False
    first = re.split(r"[\s,]+", text.lower(), maxsplit=1)[0]
    return text.endswith("?") or first in QUESTION_STARTS


class Agent:
    def __init__(self, config: Config, store: Store, toolbox: ToolBox, usage: UsageTracker):
        self.config = config
        self.store = store
        self.toolbox = toolbox
        self.usage = usage
        self._memory_seen: dict[tuple[int, str], str] = {}
        self._last_request_usage: dict[int, dict] = {}  # token usage of the latest Claude request per chat
        # Set by the bot: given the chat, returns why a restart must wait (it then runs it later), or None.
        self.defer_restart: Callable[[int], str | None] | None = None
        self.apply_claude_account()

    @property
    def provider(self) -> str:
        saved = self.store.load_settings().get("provider", "codex")
        return saved if saved in self.available_providers() else "codex"

    @property
    def claude_account(self) -> str:
        saved = self.store.load_settings().get("claude_account", "1")
        return saved if saved in self.config.claude_tokens else next(iter(self.config.claude_tokens), "1")

    def apply_claude_account(self) -> None:
        """Claude Code and the child processes it starts read the chosen account's token from the environment."""
        token = self.config.claude_tokens.get(self.claude_account)
        if token:
            os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = token

    def set_claude_account(self, num: str) -> None:
        self.set_option("claude_account", num)
        self.apply_claude_account()
        self.usage.clear_limits()  # the other account has its own limits; a rejection is recorded again if it is out too

    @property
    def task_provider(self) -> str:
        """Provider for scheduled and background jobs: they must not silently spend OpenRouter balance."""
        return "codex" if self.provider == "openrouter" else self.provider

    def available_providers(self) -> list[str]:
        providers = ["codex"]
        if self.claude_ready():
            providers.append("claude")
        if self.kimi_cli():
            providers.append("kimi")
        if self.deepseek_harness_cli():
            providers.append("deepseek_harness")
        if self.opencode_cli():
            providers.append("opencode")
        if self.grok_cli():
            providers.append("grok")
        if self.antigravity_acp():
            providers.append("antigravity")
        if self.config.zai_api_key:
            providers.append("zai")
        if self.config.deepseek_api_key:
            providers.append("deepseek_api")
        if self.config.openrouter_api_key:
            providers.append("openrouter")
        return providers

    @classmethod
    def claude_ready(cls) -> bool:
        """Claude Code (bundled with the Agent SDK) has a subscription token, an API key or a CLI login."""
        return bool(
            os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY") or cls.claude_cli()
        )

    @staticmethod
    def claude_cli() -> str | None:
        local_cli = Path.home() / ".local" / "bin" / "claude"
        return str(local_cli) if local_cli.is_file() else shutil.which("claude")

    @staticmethod
    def antigravity_acp() -> str | None:
        local_server = Path.home() / ".local" / "opt" / "antigravity-acp" / "1.4.5" / "agy_acp_server.par"
        return str(local_server) if local_server.is_file() else None

    @staticmethod
    def kimi_cli() -> str | None:
        local_cli = Path.home() / ".local" / "opt" / "kimi-code" / "bin" / "kimi"
        return str(local_cli) if local_cli.is_file() else shutil.which("kimi")

    @staticmethod
    def deepseek_harness_cli() -> str | None:
        local_cli = Path.home() / ".local" / "opt" / "deepseek-harness" / "node_modules" / ".bin" / "dsh"
        return str(local_cli) if local_cli.is_file() else shutil.which("dsh")

    @staticmethod
    def grok_cli() -> str | None:
        local_cli = Path.home() / ".grok" / "bin" / "grok"
        return str(local_cli) if local_cli.is_file() else shutil.which("grok")

    @staticmethod
    def opencode_cli() -> str | None:
        local_cli = Path.home() / ".local" / "opt" / "opencode" / "node_modules" / ".bin" / "opencode"
        return str(local_cli) if local_cli.is_file() else shutil.which("opencode")

    def deepseek_harness_home(self) -> Path:
        return Path.home() / ".local" / "share" / "telegram-voice-agent" / "deepseek-harness"

    @property
    def provider_label(self) -> str:
        return self.provider_label_for(self.provider)

    @staticmethod
    def provider_label_for(provider: str) -> str:
        return PROVIDER_LABELS.get(provider, provider)

    def model_options(self, provider: str | None = None) -> list[str]:
        return spec_for(provider or self.provider).models(self)

    @property
    def zai_model(self) -> str:
        return os.environ.get("ZAI_MODEL") or ZAI_MODELS[0]

    @property
    def model(self) -> str:
        return self.model_for(self.provider)

    def model_for(self, provider: str) -> str:
        return spec_for(provider).current_model(self)

    def task_model(self, provider: str, department: str) -> str:
        """Department jobs and background tasks run on the cheaper task model to spare the subscription limits."""
        return (
            self.config.department_models.get(department, {}).get(provider)
            or self.config.task_models.get(provider)
            or self.model_for(provider)
        )

    @property
    def fallback_model(self) -> str | None:
        return self.store.load_settings().get("fallback", self.config.fallback_model)

    @property
    def effort(self) -> str:
        return self.store.load_settings().get("effort", self.config.effort)

    def set_option(self, key: str, value: str) -> None:
        settings = self.store.load_settings()
        if key == "model":
            provider = self.provider
            settings[f"model_{provider}"] = value
            if provider == "codex":
                settings["model"] = value
        else:
            settings[key] = value
        self.store.save_settings(settings)

    def limited(self) -> bool:
        """Scheduled jobs must wait: they would run on Claude and its subscription limit is out."""
        return self.task_provider == "claude" and self.usage.limited()

    def reset(self, chat_id: int) -> None:
        self._memory_seen = {key: value for key, value in self._memory_seen.items() if key[0] != chat_id}
        self.store.clear_session(chat_id)
        self.store.clear_provider_sessions(chat_id)
        self.store.clear_openrouter_history(chat_id)
        settings = self.store.load_settings()
        if chat_id in settings.get("handoff_chats", []):
            settings["handoff_chats"] = [c for c in settings["handoff_chats"] if c != chat_id]
            self.store.save_settings(settings)

    def session_id(self, chat_id: int, provider: str | None = None) -> str | None:
        """The session a new turn for this chat would resume, if any (for the pending-turn record)."""
        provider = provider or self.provider
        if provider == "codex":
            return self._session(chat_id)
        if provider == "claude":
            return self._claude_session(chat_id)
        return self.store.load_provider_session(chat_id, provider)

    def _auto_new(self, chat_id: int, usage: dict) -> str:
        """Near a full context window, start a new Claude conversation that gets the latest messages handed over."""
        used = (
            usage.get("input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
        )
        fraction = used / MODEL_CONTEXT_WINDOW
        if fraction < AUTO_NEW_THRESHOLD:
            return ""
        self.store.clear_provider_sessions(chat_id, "claude")
        self._memory_seen.pop((chat_id, "claude"), None)
        settings = self.store.load_settings()
        settings["handoff_chats"] = sorted({*settings.get("handoff_chats", []), chat_id})
        self.store.save_settings(settings)
        return f"\n\n🧹 Контекст заполнен на {fraction * 100:.0f}% — дальше продолжу в новой беседе, последние сообщения возьму с собой."

    def _take_handoff(self, chat_id: int) -> str:
        settings = self.store.load_settings()
        chats = settings.get("handoff_chats", [])
        if chat_id not in chats:
            return ""
        settings["handoff_chats"] = [c for c in chats if c != chat_id]
        self.store.save_settings(settings)
        rows = self.toolbox.history.recent(chat_id, HANDOFF_MESSAGES)
        if not rows:
            return ""
        lines = []
        for when, role, text in rows:
            if len(text) > HANDOFF_MESSAGE_CHARS:
                text = text[:HANDOFF_MESSAGE_CHARS] + " …"
            lines.append(f"[{when}] {'User' if role == 'user' else 'You'}: {text}")
        return (
            "<previous_conversation>\nThe previous conversation ended (full context or a long pause), so a new one was "
            "started automatically. Its latest messages are below; continue seamlessly without mentioning "
            "the switch. Use search_history for older details.\n\n" + "\n\n".join(lines) + "\n</previous_conversation>\n\n"
        )

    def _memory_text(self, chat_id: int | None = None) -> str:
        memory = self.store.load_memory()
        text = (
            "Long-term memory (key: value):\n" + "\n".join(f"- {k}: {v}" for k, v in memory.items())
            if memory else "Long-term memory is empty."
        )
        if self.store.is_private(chat_id):
            private = self.store.load_private_memory(chat_id)
            text += (
                "\n\nThis is a private topic with its own base: remember/forget here change only the memory "
                "below, other chats never see it or this topic's history. Keep this topic's personal "
                "notes there, not in the common memory or in office files.\nPrivate memory:\n"
                + ("\n".join(f"- {k}: {v}" for k, v in private.items()) or "(empty)")
            )
        return text

    def _session(self, chat_id: int) -> str | None:
        """The Codex thread id saved for this Telegram chat."""
        return self.store.load_session(chat_id)

    def _claude_session(self, chat_id: int) -> str | None:
        """The chat's Claude Code session id, if its transcript still exists."""
        session_id = self.store.load_provider_session(chat_id, "claude")
        config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        if not session_id:
            return None
        transcripts = list(config_dir.glob(f"projects/*/{session_id}.jsonl"))
        if not transcripts:
            log.warning("Session %s for chat %s is gone; starting a new one", session_id, chat_id)
            return None
        # After a long pause a fresh conversation is much cheaper than re-reading the whole old one;
        # memory carries what matters.
        if time.time() - transcripts[0].stat().st_mtime > SESSION_IDLE_HOURS * 3600:
            log.info("Session %s for chat %s idle for %s h; starting a new one", session_id, chat_id, SESSION_IDLE_HOURS)
            return None
        return session_id

    def _fallback_ready(self) -> bool:
        return bool(self.fallback_model and self.config.openrouter_api_key)

    async def handle(
        self, chat_id: int, text: str, io: ChatIO, *, voice: bool, attachments: list[dict] | None = None,
        provider: str | None = None, language: str | None = None,
    ) -> str:
        """Run one user turn to completion and return the final reply text.

        attachments are extra content blocks (images, PDFs) sent before the text.
        """
        now = datetime.now(self.config.tz).strftime("%a %Y-%m-%d %H:%M")
        provider = provider or self.provider
        if provider not in self.available_providers():
            provider = "codex"
        source = "voice message" if voice else "text message"
        stamped = f"[{now} {self.config.tz.key}, {source}]\n{text}"
        claude = provider == "claude"
        if claude:
            if self.usage.limited() and self._fallback_ready():
                return await self._handle_fallback(chat_id, text, stamped, io, attachments)
            self.usage.check_limit()

        # Short standalone questions go to the fast model; work and follow-ups stay on the main one.
        fast = self.config.fast_models.get(provider)
        model = fast if fast and not attachments and _is_simple(text) else self.model_for(provider)

        # Memory goes along with a new session, and later only when it changed.
        session_id = self.session_id(chat_id, provider)
        if session_id is None and self.store.load_provider_session(chat_id, provider):
            # The old session expired (idle pause or lost transcript): carry the latest messages over.
            settings = self.store.load_settings()
            settings["handoff_chats"] = sorted({*settings.get("handoff_chats", []), chat_id})
            self.store.save_settings(settings)
        memory_text = self._memory_text(chat_id)
        prompt = stamped
        if session_id is None:
            prompt = self._take_handoff(chat_id) + prompt
        memory_key = (chat_id, provider)
        if session_id is None or self._memory_seen.get(memory_key) != memory_text:
            prompt = f"<memory>\n{memory_text}\n</memory>\n\n{prompt}"
        # Back from fallback mode: tell Claude what the backup model did meanwhile.
        fallback_log = self.store.load_fallback(chat_id).get("log") if claude else None
        if fallback_log:
            prompt = (
                "<fallback_log>\nWhile the subscription limit was exhausted, a backup model handled these "
                "messages in restricted mode:\n" + "\n\n".join(fallback_log) + "\n</fallback_log>\n"
                "Claude is back: say so in one short line at the start of your reply.\n\n" + prompt
            )

        content = [*(attachments or []), {"type": "text", "text": prompt}]
        result, reply = await self._run(chat_id, content, io, session_id, model, provider=provider, language=language)
        if claude and result.is_error and self.usage.limited() and self._fallback_ready():
            # The limit ran out during this turn: the backup model takes the message over.
            return await self._handle_fallback(chat_id, text, stamped, io, attachments)
        if provider == "codex":
            self.store.save_session(chat_id, result.session_id)
        else:
            self.store.save_provider_session(chat_id, provider, result.session_id)
        self._memory_seen[memory_key] = memory_text
        if fallback_log:
            self.store.save_fallback(chat_id, None)
        if claude:
            reply += self._auto_new(chat_id, self._last_request_usage.pop(chat_id, None) or {})
        return f"⚡ {reply}" if model != self.model_for(provider) else reply

    async def _handle_fallback(
        self, chat_id: int, text: str, stamped: str, io: ChatIO, attachments: list[dict] | None
    ) -> str:
        """One turn on the backup model (OpenRouter), in its own session, logged for Claude's return."""
        state = self.store.load_fallback(chat_id)
        model = self.fallback_model
        # A session is only resumed by the model that started it.
        session_id = state.get("session") if state.get("model") == model else None
        prompt = stamped
        if session_id is None:
            prompt = f"<memory>\n{self._memory_text(chat_id)}\n</memory>\n\n{prompt}"
        content = [*(attachments or []), {"type": "text", "text": prompt}]
        result, reply = await claude_backend.run(self, chat_id, content, io, session_id, model, fallback=True)
        log_entry = f"User: {text[:400]}\nBackup model: {reply[:600]}"
        self.store.save_fallback(chat_id, {"session": result.session_id, "model": model, "log": [*state.get("log", []), log_entry]})
        return f"🔄 {reply}"

    async def handle_task(self, chat_id: int, department: str, instructions: str, text: str, io: ChatIO) -> str:
        """Run a scheduled job as a department's own agent: a fresh session that leaves the chat alone."""
        provider = self.task_provider
        if provider == "claude":
            self.usage.check_limit()
        now = datetime.now(self.config.tz).strftime("%a %Y-%m-%d %H:%M")
        text = (
            f"<memory>\n{self._memory_text(chat_id)}\n</memory>\n\n"
            f"[{now} {self.config.tz.key}, scheduled job]\n"
            f"You are working as the \"{department}\" department of the office, not chatting live. "
            f"Your department's instructions:\n<instructions>\n{instructions or '(none yet)'}\n</instructions>\n\n"
            f"Carry out this job and end with a short report for the user:\n{text}"
        )
        # Routine department jobs also think less, and background tasks get fewer steps.
        model = self.task_model(provider, department)
        background = department == BACKGROUND_DEPARTMENT
        _, reply = await self._run(
            chat_id, [{"type": "text", "text": text}], io, None, model,
            effort=None if background else "low", max_turns=BACKGROUND_MAX_TURNS if background else None,
            provider=provider,
        )
        return reply

    async def _run(
        self, chat_id: int, content: list[dict], io: ChatIO, session_id: str | None, model: str,
        effort: str | None = None, max_turns: int | None = None, provider: str = "codex", language: str | None = None,
    ):
        """Dispatch a turn to a provider adapter using the common result shape."""
        return await spec_for(provider).run(
            self, chat_id, content, io, session_id, model, effort=effort, max_turns=max_turns, language=language,
        )
