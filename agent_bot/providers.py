"""Provider registry: maps each provider name to its label, model list, current model and run
dispatch, so agent.py looks these up instead of a long if/elif chain per concern.
"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .config import CLAUDE_MODELS, CODEX_MODELS

ANTIGRAVITY_MODELS = ["default"]
KIMI_MODELS = ["default"]
DEEPSEEK_HARNESS_MODELS = ["default"]
OPENCODE_MODELS = ["default"]
ZAI_MODELS = ["glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx", "glm-5.2", "glm-4.6"]  # GLM Coding Plan models; override with ZAI_MODEL
ZAI_BASE_URL = "https://api.z.ai/api/anthropic"
DEEPSEEK_API_MODELS = ["deepseek-flash", "deepseek-v4-pro"]
DEEPSEEK_API_BASE_URL = "https://api.deepseek.com/anthropic"
OPENROUTER_MODELS = ["deepseek/deepseek-v4.1-flash-1017", "anthropic/claude-opus-4.8", "anthropic/claude-opus-4.5",
                     "anthropic/claude-sonnet-4.6", "anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5",
                     "anthropic/claude-haiku-5.5", "openai/gpt-6.2-sol",
                     "google/gemini-4-hydrogen", "moonshotai/kimi-k3.1-pro", "z-ai/glm-5.4", "minimax/minimax-m4"]
# Backup models on OpenRouter while the Claude subscription limit is out (/fallback). Non-Anthropic
# ones run in a restricted mode.
FALLBACK_MODELS = ["deepseek/deepseek-v4.1-flash-1017", "anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5",
                   "anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5"]
PROVIDER_LABELS = {
    "codex": "Codex", "claude": "Claude Code", "antigravity": "Google Antigravity",
    "kimi": "Kimi Code · подписка", "deepseek_harness": "DeepSeek Harness · аккаунт", "opencode": "OpenCode · подписки", "grok": "Grok Build · подписка", "zai": "Z.ai GLM · подписка",
    "deepseek_api": "DeepSeek API · платный",
    "openrouter": "OpenRouter · платный резерв",
}
DEFAULT_PROVIDER = "codex"


@dataclass(frozen=True)
class ProviderSpec:
    models: Callable[[Any], list[str]]
    current_model: Callable[[Any], str]
    # (agent, chat_id, content, io, session_id, model, *, effort, max_turns, language) -> (result, reply)
    run: Callable[..., Awaitable[Any]]


def _static(models: list[str]) -> Callable[[Any], list[str]]:
    return lambda agent: models


def _fixed_model(key: str, models: list[str], default: str = "default") -> Callable[[Any], str]:
    def get(agent) -> str:
        saved = agent.store.load_settings().get(key, default)
        return saved if saved in models else default
    return get


def _claude_model(agent) -> str:
    from .config import model_provider
    settings = agent.store.load_settings()
    # "model" is where the Claude-only version kept its choice.
    for saved in (settings.get("model_claude"), settings.get("model")):
        if model_provider(saved) == "claude":
            return saved
    return agent.config.models["claude"]


def _openrouter_model(agent) -> str:
    saved = agent.store.load_settings().get("model_openrouter", OPENROUTER_MODELS[0])
    return saved if saved in OPENROUTER_MODELS else OPENROUTER_MODELS[0]


def _codex_model(agent) -> str:
    settings = agent.store.load_settings()
    saved = settings.get("model_codex", settings.get("model", agent.config.models["codex"]))
    return saved if saved in CODEX_MODELS else agent.config.models["codex"]


def _zai_model(agent) -> str:
    return agent.zai_model


async def _run_claude(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import claude
    return await claude.run(agent, chat_id, content, io, session_id, model, effort=effort, max_turns=max_turns, language=language)


async def _run_zai(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import claude
    return await claude.run(agent, chat_id, content, io, session_id, model, zai=True, max_turns=max_turns, language=language)


async def _run_deepseek_api(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import claude
    return await claude.run(agent, chat_id, content, io, session_id, model, deepseek=True, max_turns=max_turns, language=language)


async def _run_antigravity(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import antigravity
    return await antigravity.run(agent, chat_id, content, io, session_id, model, effort=effort)


async def _run_openrouter(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import openrouter
    return await openrouter.run(agent, chat_id, content, io, session_id, model)


async def _run_kimi(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import kimi
    return await kimi.run(agent, chat_id, content, io, session_id, model)


async def _run_deepseek_harness(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import deepseek_harness
    return await deepseek_harness.run(agent, chat_id, content, io, session_id, model)


async def _run_opencode(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import opencode
    return await opencode.run(agent, chat_id, content, io, session_id, model)


async def _run_grok(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import grok
    return await grok.run(agent, chat_id, content, io, session_id, model)


async def _run_codex(agent, chat_id, content, io, session_id, model, *, effort, max_turns, language):
    from .backends import codex
    return await codex.run(agent, chat_id, content, io, session_id, model, effort=effort, max_turns=max_turns)


PROVIDERS: dict[str, ProviderSpec] = {
    "claude": ProviderSpec(_static(CLAUDE_MODELS), _claude_model, _run_claude),
    "antigravity": ProviderSpec(
        _static(ANTIGRAVITY_MODELS), _fixed_model("model_antigravity", ANTIGRAVITY_MODELS), _run_antigravity,
    ),
    "openrouter": ProviderSpec(_static(OPENROUTER_MODELS), _openrouter_model, _run_openrouter),
    "kimi": ProviderSpec(_static(KIMI_MODELS), lambda agent: "default", _run_kimi),
    "deepseek_harness": ProviderSpec(_static(DEEPSEEK_HARNESS_MODELS), lambda agent: "default", _run_deepseek_harness),
    "opencode": ProviderSpec(_static(OPENCODE_MODELS), lambda agent: "default", _run_opencode),
    "grok": ProviderSpec(_static(["default"]), lambda agent: "default", _run_grok),
    "zai": ProviderSpec(lambda agent: [agent.zai_model], _zai_model, _run_zai),
    "deepseek_api": ProviderSpec(
        _static(DEEPSEEK_API_MODELS), _fixed_model("model_deepseek_api", DEEPSEEK_API_MODELS, DEEPSEEK_API_MODELS[0]),
        _run_deepseek_api,
    ),
    "codex": ProviderSpec(_static(CODEX_MODELS), _codex_model, _run_codex),
}


def spec_for(provider: str) -> ProviderSpec:
    return PROVIDERS.get(provider, PROVIDERS[DEFAULT_PROVIDER])
