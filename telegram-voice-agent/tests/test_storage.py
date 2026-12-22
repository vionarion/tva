from agent_bot.storage import Store


def test_memory_round_trip(tmp_path):
    store = Store(tmp_path)
    assert store.load_memory() == {}
    store.save_memory({"about_user": "likes tea"})
    assert store.load_memory() == {"about_user": "likes tea"}


def test_session_round_trip(tmp_path):
    store = Store(tmp_path)
    assert store.load_session(42) is None
    store.save_session(42, "thread-1")
    assert store.load_session(42) == "thread-1"
    store.clear_session(42)
    assert store.load_session(42) is None


def test_provider_sessions_are_isolated_per_provider(tmp_path):
    store = Store(tmp_path)
    store.save_provider_session(7, "claude", "sess-claude")
    store.save_provider_session(7, "kimi", "sess-kimi")
    assert store.load_provider_session(7, "claude") == "sess-claude"
    assert store.load_provider_session(7, "kimi") == "sess-kimi"

    store.clear_provider_sessions(7, "claude")
    assert store.load_provider_session(7, "claude") is None
    assert store.load_provider_session(7, "kimi") == "sess-kimi"


def test_clear_provider_sessions_without_provider_clears_all(tmp_path):
    store = Store(tmp_path)
    store.save_provider_session(1, "claude", "a")
    store.save_provider_session(1, "kimi", "b")
    store.clear_provider_sessions(1)
    assert store.load_provider_session(1, "claude") is None
    assert store.load_provider_session(1, "kimi") is None


def test_settings_round_trip(tmp_path):
    store = Store(tmp_path)
    assert store.load_settings() == {}
    store.save_settings({"provider": "claude"})
    assert store.load_settings() == {"provider": "claude"}


def test_pending_round_trip(tmp_path):
    store = Store(tmp_path)
    assert store.load_pending() is None
    store.save_pending(5, "do it", "sess", 1, provider="codex")
    pending = store.load_pending()
    assert pending["chat_id"] == 5
    assert pending["self_update"] is False
    store.mark_pending_self_update()
    assert store.load_pending()["self_update"] is True
    store.clear_pending()
    assert store.load_pending() is None
