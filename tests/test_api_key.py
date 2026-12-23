"""Claude with a pay-per-token ANTHROPIC_API_KEY, the documented default."""

import os
from types import SimpleNamespace

import pytest

from agent_bot.backends import claude
from agent_bot.config import load_config


@pytest.fixture
def base_env(tmp_path, monkeypatch):
    for name, value in {
        "TELEGRAM_BOT_TOKEN": "123:test", "ALLOWED_USER_IDS": "111, 222",
        "DATA_DIR": str(tmp_path / "data"), "WORKSPACE_DIR": str(tmp_path / "ws"), "TZ": "UTC",
    }.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def test_api_key_is_kept_and_enables_claude(base_env, make_bot):
    base_env.setenv("ANTHROPIC_API_KEY", "test-key")
    config = load_config()
    assert config.allowed_user_ids == {111, 222}
    assert config.claude_tokens == {}
    assert os.environ["ANTHROPIC_API_KEY"] == "test-key"
    assert "claude" in make_bot().agent.available_providers()


def test_subscription_token_wins_over_the_key(base_env):
    base_env.setenv("ANTHROPIC_API_KEY", "test-key")
    base_env.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    assert load_config().claude_tokens == {"1": "test-token"}
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_bot_only_secrets_do_not_reach_child_processes(base_env):
    base_env.setenv("OPENROUTER_API_KEY", "test")
    base_env.setenv("GROQ_API_KEY", "test")
    config = load_config()
    assert config.openrouter_api_key == "test"
    assert not {"TELEGRAM_BOT_TOKEN", "OPENROUTER_API_KEY", "GROQ_API_KEY"} & set(os.environ)


def test_allowed_users_are_required(base_env):
    base_env.delenv("ALLOWED_USER_IDS")
    with pytest.raises(SystemExit):
        load_config()


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_api_key_message(base_env, make_bot, status):
    base_env.setenv("ANTHROPIC_API_KEY", "test-key")
    agent = make_bot().agent
    failed = SimpleNamespace(api_error_code=None, api_error_status=status, errors=["x"], result="", subtype="error")
    text = claude._error(agent, failed, False)
    assert "ANTHROPIC_API_KEY" in text
    assert "не использовал" not in text
