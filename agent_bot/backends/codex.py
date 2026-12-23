"""Codex provider: runs through the local Codex app-server."""

import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

from ..codex_backend import CodexAppServer, app_tools
from ..tools import CUSTOM_TOOLS
from .common import SERIOUS_COMMAND, SYSTEM_PROMPT, _describe_tool, _tool_reaction

log = logging.getLogger(__name__)


async def run(
    agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str,
    effort: str | None = None, max_turns: int | None = None,
):
    """Run one Codex app-server turn and return a result compatible with UsageTracker."""
    specs = [t for t in CUSTOM_TOOLS if not (max_turns and t["name"] == "run_in_background")]
    inputs = []
    for block in content:
        if block.get("type") == "text":
            inputs.append({"type": "text", "text": block.get("text", "")})
        elif block.get("type") == "image":
            src = block.get("source", {})
            # app-server's UserInput image variant accepts a URL/file id, while
            # local Telegram uploads should use its dedicated localImage variant.
            # The previous data-URL shape was rejected as an invalid ImageReference.
            image_path = src.get("path")
            if image_path:
                inputs.append({"type": "localImage", "path": image_path})
            else:
                inputs.append({"type": "image", "imageUrl": f"data:{src['media_type']};base64,{src['data']}"})
    if not inputs:
        inputs = [{"type": "text", "text": ""}]

    final_text = ""
    tool_steps = 0
    started = time.monotonic()
    thread_id = session_id

    async def handle_message(kind: str, params: dict):
        nonlocal final_text, tool_steps
        if kind == "tool":
            name = params.get("tool", "")
            args = params.get("arguments", {})
            if isinstance(args, str):
                args = json.loads(args)
            tool_steps += 1
            step = _describe_tool(name, args)
            log.info("chat %s codex tool %s %s", chat_id, name, step)
            await io.progress(step)
            await io.react(_tool_reaction(name))
            if name == "Bash" and "tva-restart" in (args.get("command") or ""):
                agent.store.mark_pending_self_update()
            return await agent.toolbox.run(name, args, chat_id, io)
        if kind == "approval":
            command = params.get("command") or params.get("reason") or "Allow this action?"
            if agent.defer_restart and "tva-restart" in command:
                reason = agent.defer_restart(chat_id)
                if reason:
                    await io.progress(reason)
                    return False
            serious = bool(SERIOUS_COMMAND.search(command))
            return not (agent.config.confirm_commands or serious) or await io.ask_approval(command)
        if kind == "event":
            method = params.get("method", "")
            item = params.get("params", {}).get("item", {})
            if method == "item/completed" and item.get("type") == "agentMessage":
                final_text = item.get("text", final_text)
            elif method == "item/started":
                item_type = item.get("type", "")
                if item_type in ("commandExecution", "fileChange", "webSearch", "mcpToolCall"):
                    desc = item.get("command") or item.get("url") or item.get("tool") or item_type
                    await io.progress(f"🔧 {str(desc)[:180]}")
        return None

    async with CodexAppServer(Path(agent.config.data_dir) / "codex") as server:
        if thread_id:
            try:
                resumed = await server.rpc("thread/resume", {
                    "threadId": thread_id, "cwd": str(agent.config.workspace_dir),
                    "model": model, "approvalPolicy": "untrusted", "sandbox": "danger-full-access",
                })
                thread_id = resumed.get("thread", {}).get("id", thread_id)
            except Exception:
                log.info("Could not resume Codex thread %s; starting a new thread", thread_id)
                thread_id = None
        if not thread_id:
            started_thread = await server.rpc("thread/start", {
                "cwd": str(agent.config.workspace_dir), "model": model,
                "approvalPolicy": "untrusted", "sandbox": "danger-full-access",
                "developerInstructions": SYSTEM_PROMPT,
                "dynamicTools": app_tools(specs),
            })
            thread_id = started_thread.get("thread", {}).get("id")
            if not thread_id:
                raise RuntimeError("Codex did not return a thread ID")
        started_turn = await server.rpc("turn/start", {
            "threadId": thread_id, "input": inputs,
            "effort": effort or agent.effort,
            "approvalPolicy": "untrusted", "sandbox": "danger-full-access",
        }, on_message=handle_message)
        turn_id = started_turn.get("turn", {}).get("id")
        if not turn_id:
            raise RuntimeError("Codex did not return a turn ID")
        turn = await server.until_turn_done(thread_id, turn_id, handle_message)

    status = turn.get("status", "completed")
    if not final_text:
        for item in turn.get("items", []):
            if item.get("type") == "agentMessage":
                final_text = item.get("text", final_text)
    token_usage = turn.get("tokenUsage") or {}
    total = token_usage.get("total", token_usage)
    usage = {"input_tokens": total.get("inputTokens", 0), "output_tokens": total.get("outputTokens", 0)}
    result = SimpleNamespace(
        session_id=thread_id, is_error=status != "completed", subtype=status,
        usage=usage, num_turns=tool_steps + 1,
        duration_ms=round((time.monotonic() - started) * 1000),
        result=final_text, errors=[],
    )
    agent.usage.record(model, result)
    if result.is_error:
        return result, f"⚠️ Codex turn ended with status: {status}"
    return result, final_text.strip() or "Done."
