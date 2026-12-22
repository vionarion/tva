from agent_bot.bot import split_topic_key, topic_key
from agent_bot.storage import Store, settings_scope


def test_topic_key_roundtrip():
    for chat, thread in [(-1001234567890, 5), (-1009876543210, 99999)]:
        assert split_topic_key(topic_key(chat, thread)) == (chat, thread)
    assert topic_key(-1001234567890, None) == -1001234567890
    assert split_topic_key(topic_key(123456789, 7)) == (123456789, 7)
    assert topic_key(123456789, None) == 123456789


def test_topic_settings_override_global(tmp_path):
    store = Store(tmp_path)
    store.save_settings({"provider": "codex", "effort": "high"})
    key = topic_key(-1001234567890, 5)
    token = settings_scope.set(key)
    try:
        s = store.load_settings()
        s["provider"] = "claude"
        store.save_settings(s)
        assert store.load_settings()["provider"] == "claude"
        assert store.load_settings()["effort"] == "high"
    finally:
        settings_scope.reset(token)
    assert store.load_settings()["provider"] == "codex"  # global is untouched
