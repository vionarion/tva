"""A private topic has its own memory and history that other chats never see."""

import stat

from conftest import OWNER

from agent_bot.storage import atomic_write_json

TOPIC = -100500


def make_private(bot):
    atomic_write_json(bot.config.data_dir / "settings.json", {"topics": {str(TOPIC): {"private": True}}})


async def test_memory_stays_in_the_topic(bot):
    make_private(bot)
    await bot.toolbox.run("remember", {"key": "common", "value": "shared"}, OWNER, None)
    await bot.toolbox.run("remember", {"key": "diary", "value": "secret"}, TOPIC, None)
    assert bot.store.load_memory() == {"common": "shared"}
    assert bot.store.load_private_memory(TOPIC) == {"diary": "secret"}
    assert "secret" not in bot.agent._memory_text(OWNER)
    assert "secret" in bot.agent._memory_text(TOPIC)
    _, is_error = await bot.toolbox.run("forget", {"key": "diary"}, TOPIC, None)
    assert not is_error and bot.store.load_private_memory(TOPIC) == {}


def test_history_stays_in_the_topic(bot):
    make_private(bot)
    bot.history.log(OWNER, "user", "chat", "common walrus")
    bot.history.log(TOPIC, "user", "chat", "private walrus")
    assert [r[2] for r in bot.history.recent(TOPIC, 5)] == ["private walrus"]
    assert len(bot.history.search("walrus", chat_id=OWNER)) == 1
    assert len(bot.history.search("walrus")) == 1
    assert len(bot.history.search("walrus", chat_id=TOPIC)) == 2
    mode = (bot.config.data_dir / "private" / f"{TOPIC}.db").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600
