import json
import logging
import os
import subprocess
from time import sleep
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

CODEX_MODELS = ["gpt-6-luna", "gpt-5.6-terra", "gpt-5.6-luna"]
CLAUDE_MODELS = ["claude-opus-5-6", "claude-sonnet-5-6", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
CLAUDE_ALIASES = {"opus", "sonnet", "haiku"}
DEFAULT_MODELS = {"codex": "gpt-6-luna", "claude": "claude-sonnet-5-6"}


def model_provider(name: str | None) -> str | None:
    """Which provider a model setting belongs to: "codex", "claude" or None if unknown."""
    if not name:
        return None
    if name in CODEX_MODELS:
        return "codex"
    if name.startswith("claude-") or name.split("[")[0] in CLAUDE_ALIASES:
        return "claude"
    return None


SECRETS_DIR = Path(os.environ.get("TVA_SECRETS_DIR") or Path.home() / ".config" / "tva")


def _fetch_bitwarden(token: str) -> dict[str, str]:
    """Secrets of the Bitwarden Secrets Manager machine account (name -> value), with retries."""
    bws = Path.home() / ".local" / "bin" / "bws"
    env = {**os.environ, "BWS_ACCESS_TOKEN": token}
    for attempt in range(1, 4):
        try:
            out = subprocess.run([str(bws), "secret", "list", "--output", "json"], capture_output=True, text=True, timeout=30, check=True, env=env).stdout
            return {item["key"]: item["value"] for item in json.loads(out)}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            log.error("Bitwarden fetch failed (attempt %d/3)", attempt)
            sleep(5 * attempt)
    raise SystemExit("Cannot fetch secrets from Bitwarden")


def _decrypt_age(enc: Path, key: Path) -> dict[str, str]:
    age = Path.home() / ".local" / "bin" / "age"
    try:
        out = subprocess.run([str(age), "-d", "-i", str(key), str(enc)], capture_output=True, text=True, timeout=20, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("Cannot decrypt secrets.env.age")
    pairs = (line.partition("=") for line in out.splitlines() if not line.startswith("#"))
    return {n.strip(): v.strip().strip("\"'") for n, sep, v in pairs if sep and n.strip()}


def load_secrets() -> None:
    """Put secrets into os.environ (values already set win): Bitwarden if bws.token exists, else the age file."""
    token_file, enc = SECRETS_DIR / "bws.token", SECRETS_DIR / "secrets.env.age"
    if token_file.exists():
        values = _fetch_bitwarden(token_file.read_text().strip())
    elif enc.exists():
        values = _decrypt_age(enc, SECRETS_DIR / "secrets.key")
    else:
        return
    for name, value in values.items():
        os.environ.setdefault(name, value)


load_secrets()


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


@dataclass(frozen=True)
class Config:
    telegram_token: str
    allowed_user_ids: frozenset[int]
    models: dict[str, str]  # provider -> default model
    task_models: dict[str, str]  # provider -> model for scheduled and background jobs
    fast_models: dict[str, str]  # provider -> model for short standalone questions
    fallback_model: str | None  # OpenRouter backup while the Claude subscription limit is out
    openrouter_api_key: str | None
    zai_api_key: str | None  # Z.ai GLM Coding Plan key (subscription, Anthropic-compatible endpoint)
    deepseek_api_key: str | None  # DeepSeek API key (pay per token, Anthropic-compatible endpoint)
    effort: str
    whisper_model: str
    whisper_language: str | None
    groq_api_key: str | None
    confirm_commands: bool
    command_timeout: int
    max_agent_steps: int
    tz: ZoneInfo
    data_dir: Path
    workspace_dir: Path
    quiet_hours: tuple[time, time] | None
    department_models: dict[str, dict[str, str]]  # department -> provider -> model, overrides task_models
    claude_tokens: dict[str, str]  # account number -> subscription token (CLAUDE_CODE_OAUTH_TOKEN, ..._2); /account picks one


def _per_provider(name: str) -> dict[str, str]:
    """A model setting for one or more providers: TASK_MODEL="claude-sonnet-5,gpt-5.6-terra"."""
    models = {}
    for value in (v.strip() for v in os.environ.get(name, "").split(",")):
        if not value:
            continue
        provider = model_provider(value)
        if provider:
            models[provider] = value
        else:
            log.warning("Ignoring unknown model %r in %s.", value, name)
    return models


def _parse_department_models(value: str) -> dict[str, dict[str, str]]:
    """DEPARTMENT_MODELS="content=claude-haiku-5-5,content=gpt-5.6-luna,reports=claude-sonnet-5"."""
    result: dict[str, dict[str, str]] = {}
    pairs = (item.split("=", 1) for item in value.split(",") if "=" in item)
    for department, model in ((k.strip(), v.strip()) for k, v in pairs):
        provider = model_provider(model)
        if department and provider:
            result.setdefault(department, {})[provider] = model
        elif department and model:
            log.warning("Ignoring unknown model %r for department %s.", model, department)
    return result


def _parse_quiet_hours(value: str) -> tuple[time, time] | None:
    value = value.strip()
    if not value:
        return None
    try:
        start_s, end_s = value.split("-")
        start = time.fromisoformat(start_s.strip())
        end = time.fromisoformat(end_s.strip())
        return start, end
    except ValueError:
        log.warning("Malformed QUIET_HOURS=%r, ignoring", value)
        return None


def load_config() -> Config:
    # Codex reads ChatGPT sign-in credentials from CODEX_HOME (or ~/.codex).
    # The app-server will return an actionable auth error if the host is not signed in.
    # Claude Code reads its credentials from the environment. A subscription token
    # (`claude setup-token`) bills against the Claude plan; an API key bills per token.
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
        if os.environ.pop("ANTHROPIC_API_KEY", None):
            # Claude Code would prefer the key and bill the API; drop it.
            log.warning("Both CLAUDE_CODE_OAUTH_TOKEN and ANTHROPIC_API_KEY are set; using the subscription token.")
    elif os.environ.get("ANTHROPIC_API_KEY", "").strip():
        log.warning("No CLAUDE_CODE_OAUTH_TOKEN; Claude uses ANTHROPIC_API_KEY (billed per token by the API).")
    else:
        log.info("No CLAUDE_CODE_OAUTH_TOKEN: the Claude provider needs a `claude` CLI login on this host.")

    allowed = frozenset(
        int(x) for x in _required("ALLOWED_USER_IDS").replace(" ", "").split(",") if x
    )
    data_dir = Path(os.environ.get("DATA_DIR", "/app/data"))
    workspace_dir = Path(os.environ.get("WORKSPACE_DIR", "/workspace"))
    data_dir.mkdir(parents=True, exist_ok=True)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)  # sessions, memory, history: owner-only even if already present

    config = _build_config(allowed, data_dir, workspace_dir)
    # The bot keeps these in memory only: shell commands, scripts and agents it starts must not inherit them.
    for name in BOT_ONLY_SECRETS:
        os.environ.pop(name, None)
    return config


# Used by the bot itself; never passed on to agents, departments or other child processes.
BOT_ONLY_SECRETS = ("TELEGRAM_BOT_TOKEN", "GROQ_API_KEY", "OPENROUTER_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN_2", "DEEPSEEK_API_KEY")


def _build_config(allowed: frozenset[int], data_dir: Path, workspace_dir: Path) -> Config:
    return Config(
        telegram_token=_required("TELEGRAM_BOT_TOKEN"),
        allowed_user_ids=allowed,
        models={**DEFAULT_MODELS, **_per_provider("AGENT_MODEL")},
        task_models=_per_provider("TASK_MODEL"),
        fast_models=_per_provider("FAST_MODEL"),
        fallback_model=os.environ.get("FALLBACK_MODEL") or None,
        openrouter_api_key=os.environ.get("OPENROUTER_API_KEY") or None,
        zai_api_key=os.environ.get("ZAI_API_KEY") or None,
        deepseek_api_key=os.environ.get("DEEPSEEK_API_KEY") or None,
        effort=os.environ.get("AGENT_EFFORT", "high"),
        whisper_model=os.environ.get("WHISPER_MODEL", "small"),
        whisper_language=os.environ.get("WHISPER_LANGUAGE") or None,
        groq_api_key=os.environ.get("GROQ_API_KEY") or None,
        confirm_commands=os.environ.get("CONFIRM_COMMANDS", "true").lower() in ("1", "true", "yes"),
        command_timeout=int(os.environ.get("COMMAND_TIMEOUT", "300")),
        max_agent_steps=int(os.environ.get("MAX_AGENT_STEPS", "40")),
        tz=ZoneInfo(os.environ.get("TZ", "UTC")),
        data_dir=data_dir,
        workspace_dir=workspace_dir,
        quiet_hours=_parse_quiet_hours(os.environ.get("QUIET_HOURS", "")),
        department_models=_parse_department_models(os.environ.get("DEPARTMENT_MODELS", "")),
        claude_tokens={
            num: token for num, name in (("1", "CLAUDE_CODE_OAUTH_TOKEN"), ("2", "CLAUDE_CODE_OAUTH_TOKEN_2"))
            if (token := os.environ.get(name, "").strip())
        },
    )
