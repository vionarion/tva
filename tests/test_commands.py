"""Slash commands and inline buttons of an allowed user."""

from conftest import OWNER, make_context, make_update

from agent_bot.tools import BACKGROUND_DEPARTMENT


async def tap(bot, data):
    update = make_update(data=data)
    await bot.on_setting(update, make_context())
    return update.callback_query


async def test_start_lists_commands(bot):
    update = make_update()
    await bot.cmd_start(update, make_context())
    assert "/provider" in update.message.reply_text.await_args.args[0]


async def test_new_forgets_the_conversation(bot):
    bot.store.save_session(OWNER, "thread")
    await bot.cmd_new(make_update(), make_context())
    assert bot.store.load_session(OWNER) is None


async def test_stop_with_nothing_running(bot):
    update = make_update()
    await bot.cmd_stop(update, make_context())
    update.message.reply_text.assert_awaited_once_with("Nothing is running.")
    assert bot.generation[OWNER] == 1


async def test_bgreports_on_and_off(bot):
    await bot.cmd_bgreports(make_update(chat_id=-100500), make_context())
    assert bot.store.load_settings()["background_chat"] == -100500
    await bot.cmd_bgreports(make_update(), make_context("off"))
    assert "background_chat" not in bot.store.load_settings()


async def test_effort_and_model_buttons(bot):
    await tap(bot, "effort:low")
    await tap(bot, "model:gpt-5.6-terra")
    assert bot.agent.effort == "low"
    assert bot.agent.model == "gpt-5.6-terra"


async def test_unknown_values_are_refused(bot):
    for data in ("effort:extreme", "model:gpt-0", "provider:openrouter", "account:2", "voice:maybe", "language:xx"):
        query = await tap(bot, data)
        query.edit_message_text.assert_not_awaited()
    assert bot.store.load_settings() == {}


async def test_provider_button_switches_when_available(bot, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    await tap(bot, "provider:claude")
    assert bot.agent.provider == "claude"


async def test_voice_and_language_buttons(bot):
    await tap(bot, "voice:off")
    await tap(bot, "language:ru")
    assert not bot._voice_on()
    assert bot._get_language() == "ru"
    assert bot.transcriber.language == "ru"


async def test_schedule_button_cannot_touch_another_chat(bot):
    task = bot.schedule.add(-100500, "notify", "x", cron="0 8 * * *")
    await bot.on_schedule_button(make_update(data=f"sch:t:{task['id']}"), make_context())
    assert bot.schedule.get(task["id"])["enabled"] == 1
    await bot.on_schedule_button(make_update(chat_id=-100500, data=f"sch:t:{task['id']}"), make_context())
    assert bot.schedule.get(task["id"])["enabled"] == 0


async def test_background_tool_uses_the_reports_chat(bot):
    bot.store.save_settings({"background_chat": -100500})
    _, is_error = await bot.toolbox.run("run_in_background", {"task": "do it", "title": "t"}, OWNER, None)
    task = bot.schedule.tasks()[0]
    assert not is_error
    assert (task["chat_id"], task["department"]) == (-100500, BACKGROUND_DEPARTMENT)
