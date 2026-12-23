"""Shared fixtures: a real bot wired to temporary folders, with no network and no real keys."""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# config.py loads secrets on import: point it at an empty folder before anything imports it.
os.environ["TVA_SECRETS_DIR"] = tempfile.mkdtemp(prefix="tva-test-secrets-")

SECRET_ENV = (
    "TELEGRAM_BOT_TOKEN", "ALLOWED_USER_IDS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_2", "OPENROUTER_API_KEY", "ZAI_API_KEY",
    "DEEPSEEK_API_KEY", "GROQ_API_KEY", "ZAI_MODEL", "PERSONA_FILE", "DISALLOWED_TOOLS",
)
OWNER, STRANGER = 111, 999


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """No test sees the host's keys, home folder or installed provider CLIs."""
    for name in SECRET_ENV:
        monkeypatch.setenv(name, "")  # registers the old value, so whatever a test sets is undone
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OFFICE_DIR", str(tmp_path / "office"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)


@pytest.fixture
def make_config(tmp_path):
    from agent_bot.config import DEFAULT_MODELS, Config

    def make(**overrides):
        values = dict(
            telegram_token="123:test", allowed_user_ids=frozenset({OWNER}), models=dict(DEFAULT_MODELS),
            task_models={}, fast_models={}, fallback_model=None, openrouter_api_key=None, zai_api_key=None,
            deepseek_api_key=None, effort="high", whisper_model="small", whisper_language="en",
            groq_api_key="test", confirm_commands=True, command_timeout=300, max_agent_steps=40,
            tz=ZoneInfo("UTC"), data_dir=tmp_path / "data", workspace_dir=tmp_path / "workspace",
            quiet_hours=None, department_models={}, claude_tokens={},
        )
        values.update(overrides)
        values["data_dir"].mkdir(parents=True, exist_ok=True)
        values["workspace_dir"].mkdir(parents=True, exist_ok=True)
        return Config(**values)

    return make


@pytest.fixture
def make_bot(make_config):
    from agent_bot.bot import VoiceAgentBot
    from agent_bot.storage import settings_scope

    def make(**overrides):
        return VoiceAgentBot(make_config(**overrides))

    token = settings_scope.set(None)
    yield make
    settings_scope.reset(token)


@pytest.fixture
def bot(make_bot):
    app = make_bot()
    app.send = AsyncMock()
    app.application = MagicMock()
    app.application.bot = AsyncMock()
    return app


def make_update(user_id=OWNER, chat_id=OWNER, data=None, text="", thread=None):
    message = SimpleNamespace(
        message_thread_id=thread, is_topic_message=thread is not None,
        chat=SimpleNamespace(type="private" if chat_id > 0 else "supergroup"),
        text=text, reply_text=AsyncMock(), set_reaction=AsyncMock(),
    )
    query = SimpleNamespace(
        data=data, answer=AsyncMock(), edit_message_text=AsyncMock(), message=SimpleNamespace(text="Run this?"),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id), effective_chat=SimpleNamespace(id=chat_id),
        effective_message=message, message=message, callback_query=query,
    )


def make_context(*args):
    return SimpleNamespace(args=list(args), bot=AsyncMock())
