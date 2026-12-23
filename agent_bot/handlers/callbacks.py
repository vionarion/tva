"""Inline keyboard button taps: settings, schedule, ideas/todo and command approvals."""

import contextlib
import re
from types import SimpleNamespace

from telegram import Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from ..agent import EFFORTS, FALLBACK_MODELS

TELEGRAM_LIMIT = 4000


class CallbacksMixin:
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
