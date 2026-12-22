from types import SimpleNamespace

import pytest

from agent_bot.config import CLAUDE_MODELS
from agent_bot.providers import PROVIDERS, PROVIDER_LABELS, spec_for


def make_agent(settings=None):
    """A minimal stand-in for Agent: only store.load_settings, config.models and zai_model matter here."""
    store = SimpleNamespace(load_settings=lambda: dict(settings or {}))
    config = SimpleNamespace(models={"claude": "claude-sonnet-5-5", "codex": "gpt-6-luna"})
    return SimpleNamespace(store=store, config=config, zai_model="glm-4.6")


EXPECTED_PROVIDERS = {
    "claude", "codex", "kimi", "deepseek_harness", "opencode", "grok", "zai", "deepseek_api", "openrouter", "antigravity",
}


def test_registry_covers_every_known_provider():
    assert set(PROVIDERS) == EXPECTED_PROVIDERS
    assert set(PROVIDER_LABELS) == EXPECTED_PROVIDERS


def test_unknown_provider_falls_back_to_codex():
    assert spec_for("nonexistent") is PROVIDERS["codex"]


def test_claude_model_list_and_default():
    agent = make_agent()
    assert spec_for("claude").models(agent) == CLAUDE_MODELS
    assert spec_for("claude").current_model(agent) == "claude-sonnet-5-5"


def test_claude_model_prefers_saved_claude_model():
    agent = make_agent({"model_claude": "claude-opus-5-5"})
    assert spec_for("claude").current_model(agent) == "claude-opus-5-5"


def test_claude_model_ignores_a_codex_model_saved_under_the_old_key():
    agent = make_agent({"model": "gpt-6-luna"})
    assert spec_for("claude").current_model(agent) == "claude-sonnet-5-5"


def test_codex_model_list_and_default():
    agent = make_agent()
    assert spec_for("codex").current_model(agent) == "gpt-6-luna"
    assert "gpt-6-luna" in spec_for("codex").models(agent)


def test_codex_model_rejects_a_model_outside_its_list():
    agent = make_agent({"model_codex": "not-a-real-model"})
    assert spec_for("codex").current_model(agent) == "gpt-6-luna"


def test_zai_model_follows_the_agent():
    agent = make_agent()
    assert spec_for("zai").models(agent) == ["glm-4.6"]
    assert spec_for("zai").current_model(agent) == "glm-4.6"


@pytest.mark.parametrize("provider", ["kimi", "deepseek_harness", "opencode", "grok"])
def test_subscription_harness_providers_only_have_a_default_model(provider):
    agent = make_agent()
    assert spec_for(provider).models(agent) == ["default"]
    assert spec_for(provider).current_model(agent) == "default"


def test_openrouter_model_falls_back_to_the_first_known_model():
    agent = make_agent({"model_openrouter": "unknown/model"})
    models = spec_for("openrouter").models(agent)
    assert spec_for("openrouter").current_model(agent) == models[0]
