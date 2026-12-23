"""Claude provider: runs through the Claude Agent SDK. Also backs the Z.ai and DeepSeek API
providers and the OpenRouter fallback, which all talk Claude Code through an Anthropic-compatible
endpoint (zai=True / deepseek=True / fallback=True pick the endpoint and the restrictions)."""

import logging
import os
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultError,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolUseBlock,
    query,
)

from ..providers import DEEPSEEK_API_BASE_URL, ZAI_BASE_URL
from ..tools import CUSTOM_TOOLS, MCP_SERVER_NAME
from .common import CLAUDE_SYSTEM_PROMPT, FALLBACK_PROMPT, PAID_FALLBACK_PROMPT, _describe_tool, _tool_reaction

log = logging.getLogger(__name__)


def _options(
    agent, chat_id: int, io, session_id: str | None, model: str, fallback: bool = False,
    effort: str | None = None, max_turns: int | None = None, language: str | None = None, zai: bool = False,
    deepseek: bool = False,
) -> ClaudeAgentOptions:
    app_dir = Path(agent.config.workspace_dir).resolve().parent
    restricted = fallback and not model.startswith("anthropic/")

    async def can_use_tool(name: str, args: dict[str, Any], ctx: ToolPermissionContext):
        if fallback and name.endswith("run_in_background"):
            return PermissionResultDeny(
                message="Background tasks are paused in backup mode; they run once the subscription is back."
            )
        if restricted:
            return await fallback_permission(name, args)
        if name == "Bash" and "tva-restart" in (args.get("command") or "") and agent.defer_restart:
            if reason := agent.defer_restart(chat_id):
                return PermissionResultDeny(message=reason)
        # Claude runs the task and reports afterwards; it asks only when CONFIRM_COMMANDS is on.
        if name == "Bash" and agent.config.confirm_commands:
            if not await io.ask_approval(args.get("command", "")):
                return PermissionResultDeny(
                    message="The user denied this command. Do not run it; ask what they want instead."
                )
        return PermissionResultAllow()

    async def fallback_permission(name: str, args: dict[str, Any]):
        """Restricted mode: no changes to the bot or the office, no restarts, every command approved."""
        deny = None
        if name in ("Write", "Edit", "NotebookEdit"):
            path = Path(args.get("file_path") or args.get("notebook_path") or "").resolve()
            if path.is_relative_to(app_dir):
                deny = "In fallback mode the bot's code, settings and office can't be changed."
        elif name == "Bash":
            if "tva-restart" in (args.get("command") or ""):
                deny = "The bot can't be restarted in fallback mode."
            elif not await io.ask_approval(args.get("command", "")):
                deny = "The user denied this command. Do not run it; ask what they want instead."
        if deny:
            return PermissionResultDeny(message=deny)
        return PermissionResultAllow()

    timeout_ms = str(agent.config.command_timeout * 1000)
    env = {"BASH_DEFAULT_TIMEOUT_MS": timeout_ms, "BASH_MAX_TIMEOUT_MS": timeout_ms}
    prompt = CLAUDE_SYSTEM_PROMPT
    if fallback:
        # Claude Code talks to OpenRouter's Anthropic-compatible API with the backup model everywhere.
        env |= {
            "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
            "ANTHROPIC_AUTH_TOKEN": agent.config.openrouter_api_key,
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        prompt += FALLBACK_PROMPT if restricted else PAID_FALLBACK_PROMPT
    if zai:
        # Claude Code talks to Z.ai's Anthropic-compatible endpoint; GLM replaces every Claude model.
        env |= {
            "ANTHROPIC_BASE_URL": ZAI_BASE_URL,
            "ANTHROPIC_AUTH_TOKEN": agent.config.zai_api_key,
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    if deepseek:
        # Claude Code talks to DeepSeek's Anthropic-compatible endpoint; DeepSeek replaces every Claude model.
        env |= {
            "ANTHROPIC_BASE_URL": DEEPSEEK_API_BASE_URL,
            "ANTHROPIC_AUTH_TOKEN": agent.config.deepseek_api_key,
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    if language == "ru":
        prompt += "\n\nIMPORTANT: Respond in Russian only. All messages, replies, and outputs must be in Russian."
    elif language == "en":
        prompt += "\n\nIMPORTANT: Respond in English only. All messages, replies, and outputs must be in English."
    # Background tasks can't start further background tasks.
    specs = [s for s in CUSTOM_TOOLS if not (max_turns and s["name"] == "run_in_background")]
    return ClaudeAgentOptions(
        system_prompt={"type": "preset", "preset": "claude_code", "append": prompt},
        model=model,
        effort=None if (fallback or zai or deepseek) else (effort or agent.effort),
        cwd=agent.config.workspace_dir,
        resume=session_id,
        disallowed_tools=[t for t in os.environ.get("DISALLOWED_TOOLS", "").replace(" ", "").split(",") if t],
        max_turns=max_turns or agent.config.max_agent_steps,
        mcp_servers={MCP_SERVER_NAME: agent.toolbox.server(chat_id, io, specs)},
        # Tool calls go through can_use_tool: Telegram approval for Bash, the rest allowed.
        permission_mode="default",
        can_use_tool=can_use_tool,
        # workspace/CLAUDE.md and workspace/.claude/ work like in any Claude Code project.
        setting_sources=["project"],
        env=env,
        stderr=lambda line: log.debug("claude: %s", line),
    )


async def run(
    agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str,
    fallback: bool = False, effort: str | None = None, max_turns: int | None = None, language: str | None = None,
    zai: bool = False, deepseek: bool = False,
) -> tuple[ResultMessage, str]:
    """Run Claude Code on one user message; return its result and the reply text."""
    # Images and PDFs go to Claude as native content blocks; the local path is only for Codex.
    blocks = [
        {**b, "source": {k: v for k, v in b["source"].items() if k != "path"}} if "source" in b else b
        for b in content
    ]

    async def prompt():
        # Streaming input: required for can_use_tool, and lets images ride along.
        yield {"type": "user", "message": {"role": "user", "content": blocks}, "parent_tool_use_id": None}

    reply_parts: list[str] = []
    result: ResultMessage | None = None
    options = _options(agent, chat_id, io, session_id, model, fallback, effort, max_turns, language, zai, deepseek)
    try:
        async for message in query(prompt=prompt(), options=options):
            if isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
                if message.usage:  # per request; the result's usage adds up all the steps of the turn
                    agent._last_request_usage[chat_id] = message.usage
                if message.error:
                    log.warning("Assistant error: %s", message.error)
                texts = [b.text.strip() for b in message.content if isinstance(b, TextBlock) and b.text.strip()]
                tool_uses = [b for b in message.content if isinstance(b, ToolUseBlock)]
                if tool_uses:
                    # Progress notes and any text Claude wrote before its tool calls.
                    for block in message.content:
                        if isinstance(block, ThinkingBlock) and block.thinking.strip():
                            await io.progress(f"💭 {block.thinking.strip()[:200]}")
                        elif isinstance(block, TextBlock) and block.text.strip():
                            await io.progress(f"💬 {block.text.strip()[:200]}")
                    for block in tool_uses:
                        # Only what the user sees anyway: file contents and edits stay out of the journal.
                        step = _describe_tool(block.name, block.input)
                        log.info("chat %s tool %s %s", chat_id, block.name, step)
                        await io.progress(step)
                        if block.name == "Bash" and "tva-restart" in (block.input.get("command") or ""):
                            agent.store.mark_pending_self_update()
                    await io.react(_tool_reaction(tool_uses[-1].name))
                    reply_parts = []
                else:
                    reply_parts.extend(texts)
            elif isinstance(message, RateLimitEvent):
                if not (fallback or zai or deepseek):
                    agent.usage.record_limit(message.rate_limit_info)
            elif isinstance(message, ResultMessage):
                result = message
    except ResultError:
        # The CLI yields the error result, then exits non-zero; the result is enough to reply.
        if result is None:
            raise

    if result is None:
        raise RuntimeError("Claude Code exited without a result.")
    agent.usage.record(model, result)

    reply = (result.result or "\n\n".join(reply_parts)).strip()
    if result.subtype == "error_max_turns":
        reply = (reply + "\n\n" if reply else "") + "(Упёрся в лимит шагов — напиши «продолжай», и я доделаю.)"
    elif result.is_error:
        reply = f"⚠️ {_error(agent, result, fallback)}"
    return result, reply or "Done."


def _error(agent, result: ResultMessage, fallback: bool) -> str:
    """A readable reason for a failed Claude Code turn."""
    if agent.usage.limited() and not fallback:
        return agent.usage.limit_message()
    api_error_code = getattr(result, "api_error_code", None)
    api_error_status = getattr(result, "api_error_status", None)
    if api_error_code or api_error_status:
        log.warning(
            "Claude Code request rejected (code=%s, status=%s)",
            api_error_code or "unknown", api_error_status or "unknown",
        )
    uses_api_key = bool(os.environ.get("ANTHROPIC_API_KEY")) and not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if uses_api_key and (api_error_code or api_error_status in (401, 403)):
        return (
            "Claude отклонил запрос по API-ключу. Проверь ANTHROPIC_API_KEY, баланс и права ключа "
            "в консоли Anthropic. Пока можно выбрать другого провайдера через /provider."
        )
    if api_error_code == "oauth_not_allowed_for_organization":
        return (
            "Claude Pro подключён, но текущая организация запрещает Claude Code. "
            "API-ключ не использовал. Пока можно выбрать Codex через /provider; для Claude нужно "
            "включить доступ Claude Code в аккаунте или организации Anthropic."
        )
    if api_error_status == 403:
        return (
            "Claude отклонил запрос для текущего аккаунта (доступ запрещён). "
            "API-ключ не использовал. Пока можно выбрать Codex через /provider; проверь доступ "
            "Claude Code в аккаунте или организации Anthropic."
        )
    return "; ".join(result.errors or []) or result.result or result.subtype
