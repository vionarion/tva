"""/usage and /memory, including the short memory digest."""

import hashlib
import json
import logging
import os
from datetime import datetime

import httpx
from telegram import Update
from telegram.ext import ContextTypes

from ..storage import atomic_write_json

log = logging.getLogger(__name__)


class UsageMemoryMixin:
    async def cmd_usage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        # Subscription limits are known only for Claude; other providers show local counts.
        claude = self.agent.provider == "claude"
        live = await self.usage.live_limits(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")) if claude else None
        # An API key is billed per token, so the subscription footnote would be wrong.
        subscription = claude and bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or not os.environ.get("ANTHROPIC_API_KEY"))
        text = (
            f"{live or self.usage.summary(claude=subscription)}\n\n{self.usage.summary_ru()}"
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
        atomic_write_json(cache_path, cache)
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
