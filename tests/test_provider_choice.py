"""Which provider and model take a turn, and when the backup model steps in."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import OWNER

from agent_bot.backends import claude
from agent_bot.usage import LimitReached


def result(session="s1", is_error=False):
    return SimpleNamespace(session_id=session, is_error=is_error)


@pytest.fixture
def agent(make_bot, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    bot = make_bot(openrouter_api_key="test", fallback_model="backup/model")
    bot.agent._run = AsyncMock(return_value=(result(), "main reply"))
    return bot.agent


def exhaust_limit(agent):
    agent.usage.record_limit(SimpleNamespace(
        rate_limit_type="five_hour", status="rejected", resets_at=int(time.time()) + 3600, utilization=1.0,
    ))


def test_codex_is_the_default_and_the_safety_net(make_bot):
    agent = make_bot().agent
    assert agent.available_providers() == ["codex"]
    agent.store.save_settings({"provider": "claude"})  # saved earlier, the key is gone now
    assert agent.provider == "codex"


def test_keys_make_providers_available(make_bot, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    agent = make_bot(zai_api_key="z", deepseek_api_key="d", openrouter_api_key="o").agent
    assert agent.available_providers() == ["codex", "claude", "zai", "deepseek_api", "openrouter"]


def test_scheduled_jobs_never_spend_openrouter(agent):
    agent.set_option("provider", "openrouter")
    assert agent.task_provider == "codex"


def test_task_model_priority(make_bot):
    agent = make_bot(task_models={"codex": "gpt-5.6-terra"}, department_models={"news": {"codex": "gpt-5.6-luna"}}).agent
    assert agent.task_model("codex", "news") == "gpt-5.6-luna"
    assert agent.task_model("codex", "other") == "gpt-5.6-terra"


async def test_turn_saves_the_provider_session(agent):
    agent.set_option("provider", "claude")
    assert await agent.handle(OWNER, "do the work", None, voice=False) == "main reply"
    assert agent.store.load_provider_session(OWNER, "claude") == "s1"
    assert agent.store.load_session(OWNER) is None


async def test_exhausted_limit_goes_to_the_backup_model(agent, monkeypatch):
    backup = AsyncMock(return_value=(result("b1"), "backup reply"))
    monkeypatch.setattr(claude, "run", backup)
    agent.set_option("provider", "claude")
    exhaust_limit(agent)
    assert await agent.handle(OWNER, "hello", None, voice=False) == "🔄 backup reply"
    agent._run.assert_not_awaited()
    assert backup.await_args.kwargs == {"fallback": True}
    assert agent.store.load_fallback(OWNER)["model"] == "backup/model"


async def test_limit_hit_during_the_turn(agent, monkeypatch):
    monkeypatch.setattr(claude, "run", AsyncMock(return_value=(result("b1"), "backup reply")))

    async def hits_limit(*args, **kwargs):
        exhaust_limit(agent)
        return result(is_error=True), "failed"

    agent._run = hits_limit
    agent.set_option("provider", "claude")
    assert await agent.handle(OWNER, "hello", None, voice=False) == "🔄 backup reply"


async def test_without_a_backup_the_turn_is_refused(make_bot, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    agent = make_bot().agent
    agent.set_option("provider", "claude")
    exhaust_limit(agent)
    with pytest.raises(LimitReached):
        await agent.handle(OWNER, "hello", None, voice=False)
    assert agent.limited()


async def test_backup_history_is_told_to_claude_once(agent):
    agent.set_option("provider", "claude")
    agent.store.save_fallback(OWNER, {"log": ["User: hi\nBackup model: yo"]})
    await agent.handle(OWNER, "back?", None, voice=False)
    assert "<fallback_log>" in agent._run.await_args.args[1][-1]["text"]
    assert agent.store.load_fallback(OWNER) == {}


async def test_short_question_uses_the_fast_model(make_bot):
    agent = make_bot(fast_models={"codex": "gpt-5.6-terra"}).agent
    agent._run = AsyncMock(return_value=(result(), "42"))
    assert await agent.handle(OWNER, "why is the sky blue?", None, voice=False) == "⚡ 42"
    assert await agent.handle(OWNER, "restart the server", None, voice=False) == "42"
