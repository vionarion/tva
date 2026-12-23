"""Only users from ALLOWED_USER_IDS get anything out of the bot."""

import pytest
from conftest import OWNER, STRANGER, make_context, make_update
from telegram.ext import CallbackQueryHandler, CommandHandler

from agent_bot.bot import VoiceAgentBot
from agent_bot.handlers.commands import COMMANDS

COMMAND_HANDLERS = [
    "cmd_new", "cmd_stop", "cmd_duty", "cmd_bgreports", "cmd_provider", "cmd_account", "cmd_model", "cmd_effort",
    "cmd_fallback", "cmd_language", "cmd_voice", "cmd_usage", "cmd_memory", "cmd_todo", "cmd_ideas",
    "cmd_wishlist", "cmd_schedule", "cmd_kimi_login", "cmd_grok_login", "cmd_deepseek_login",
    "cmd_deepseek_login_done",
]
CALLBACKS = {
    "on_setting": "provider:codex", "on_approval": "ok:abc", "on_schedule_button": "sch:t:1",
    "on_done_button": "idx:d:todo:x:0:x",
}


def test_every_command_and_button_is_registered(make_bot):
    handlers = [h for group in make_bot().application.handlers.values() for h in group]
    names = {name for h in handlers if isinstance(h, CommandHandler) for name in h.commands}
    assert {name for name, _ in COMMANDS} <= names
    assert {"start", "kimi_login", "grok_login", "deepseek_login", "deepseek_login_done"} <= names
    assert {h.callback.__name__ for h in handlers if isinstance(h, CallbackQueryHandler)} == set(CALLBACKS)
    assert all(hasattr(VoiceAgentBot, name) for name in COMMAND_HANDLERS)


@pytest.mark.parametrize("name", COMMAND_HANDLERS)
async def test_commands_ignore_strangers(bot, name):
    bot.store.save_settings({"effort": "high"})
    bot.store.save_session(OWNER, "thread")
    update = make_update(user_id=STRANGER)
    await getattr(bot, name)(update, make_context())
    update.message.reply_text.assert_not_awaited()
    bot.send.assert_not_awaited()
    assert bot.store.load_settings() == {"effort": "high"}
    assert bot.store.load_session(OWNER) == "thread"


@pytest.mark.parametrize("name, data", CALLBACKS.items())
async def test_buttons_reject_strangers(bot, name, data):
    update = make_update(user_id=STRANGER, data=data)
    await getattr(bot, name)(update, make_context())
    update.callback_query.answer.assert_awaited_once_with("Not authorized")
    update.callback_query.edit_message_text.assert_not_awaited()


@pytest.mark.parametrize("name", ["cmd_start", "on_text", "on_voice", "on_file"])
async def test_strangers_only_learn_their_id(bot, name):
    update = make_update(user_id=STRANGER, text="delete everything")
    await getattr(bot, name)(update, make_context())
    reply = update.message.reply_text.await_args.args[0]
    assert reply == f"Not authorized. Your Telegram user id is {STRANGER}."
    assert bot.store.load_pending() is None
