"""Settings commands: provider, model, effort, fallback, account, voice, language."""

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..agent import EFFORTS, FALLBACK_MODELS

log = logging.getLogger(__name__)


class SettingsMixin:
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
