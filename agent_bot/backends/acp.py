"""Common engine for ACP-compatible subscription harnesses (Kimi, DeepSeek Harness, OpenCode,
Grok Build): each of those providers only differs in its binary, CLI args and env, so this is
the one place that speaks the ACP protocol over stdio."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .common import SYSTEM_PROMPT, _serious_tool_call

log = logging.getLogger(__name__)


async def run_acp_provider(
    agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str,
    *, provider: str, label: str, command: list[str], extra_env: dict[str, str] | None = None,
):
    """Run an ACP-compatible subscription harness with provider-isolated sessions."""
    prompt_parts = [b.get("text", "") for b in content if b.get("type") == "text"]
    if any(b.get("type") == "image" for b in content):
        prompt_parts.append("An attached image is saved at the path stated in the message; inspect it from the workspace if needed.")
    prompt = f"{SYSTEM_PROMPT}\n\n" + "\n\n".join(p for p in prompt_parts if p)
    started = time.monotonic()
    final_text = ""
    conversation_id = session_id
    usage: dict[str, Any] = {}
    turns = 0
    status = ""
    failure_code: int | str | None = None
    login_required = False

    env = {
        "HOME": str(Path.home()),
        "PATH": f"{Path(command[0]).parent}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
        "USER": os.environ.get("USER", "claude"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
    }
    env.update(extra_env or {})
    proc = await asyncio.create_subprocess_exec(
        *command, cwd=str(agent.config.workspace_dir), env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.create_task(proc.stderr.read())
    request_id = 0

    async def rpc(method: str, params: dict) -> dict:
        nonlocal request_id, failure_code, login_required
        request_id += 1
        this_id = request_id
        payload = {"jsonrpc": "2.0", "id": this_id, "method": method, "params": params}
        proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise RuntimeError(f"{label} ACP session closed")
            message = json.loads(line)
            if message.get("id") == this_id:
                if message.get("error"):
                    error = message["error"]
                    failure_code = error.get("code")
                    detail = str(error.get("message", "")).lower()
                    if (provider == "kimi" and failure_code == -32000) or (
                        provider == "deepseek_harness" and (
                            "account_sign_in_required" in detail or "sign in" in detail
                        )
                    ) or any(
                        word in detail for word in ("auth", "login", "credential", "oauth")
                    ):
                        login_required = True
                        raise RuntimeError(f"{label} subscription account login required")
                    raise RuntimeError(f"{label} ACP request failed")
                return message.get("result", {})
            await handle_server_message(message)

    async def handle_server_message(message: dict) -> None:
        nonlocal final_text
        method = message.get("method")
        params = message.get("params") or {}
        if method == "session/update":
            update = params.get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                block = update.get("content") or {}
                if block.get("type") == "text":
                    final_text += block.get("text", "")
            elif kind == "tool_call":
                title = update.get("title") or update.get("kind") or f"действие {label}"
                await io.progress(f"🔧 {label}: {str(title)[:140]}")
            return
        if method != "session/request_permission" or "id" not in message:
            if method and "id" in message:
                # Any other request (fs/*, terminal/*) would wait forever for an answer.
                reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not supported"}}
                proc.stdin.write((json.dumps(reply) + "\n").encode())
                await proc.stdin.drain()
            return
        options_list = params.get("options") or []
        selected = next((x for x in options_list if x.get("kind") in {"allow_once", "allow_always"}), None)
        if selected and (agent.config.confirm_commands or _serious_tool_call(params)):
            call = params.get("toolCall") or {}
            title = call.get("title") or call.get("kind") or "действие Kimi"
            if not await io.ask_approval(f"Разрешить действие {label}: {str(title)[:300]}?"):
                selected = next((x for x in options_list if x.get("kind") in {"reject_once", "reject_always"}), None)
        if not selected:
            selected = next((x for x in options_list if x.get("kind") in {"reject_once", "reject_always"}), None)
        outcome = {"outcome": "cancelled"}
        if selected:
            outcome = {"outcome": "selected", "optionId": selected.get("optionId")}
        response = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
        proc.stdin.write((json.dumps(response) + "\n").encode())
        await proc.stdin.drain()

    try:
        await rpc("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "telegram-voice-agent", "version": "1"},
            "clientCapabilities": {
                "auth": {"terminal": False},
            },
        })
        new_session = await rpc("session/new", {
            "cwd": str(agent.config.workspace_dir), "mcpServers": [],
        }) if not session_id else await rpc("session/load", {
            "sessionId": session_id, "cwd": str(agent.config.workspace_dir), "mcpServers": [],
        })
        conversation_id = new_session.get("sessionId") or session_id
        prompt_result = await rpc("session/prompt", {
            "sessionId": conversation_id,
            "prompt": [{"type": "text", "text": prompt}],
        })
        status = prompt_result.get("stopReason", "end_turn")
        turns = 1
        result_usage = prompt_result.get("usage") or {}
        if isinstance(result_usage, dict):
            usage = {
                "input_tokens": result_usage.get("inputTokens", result_usage.get("input_tokens", 0)),
                "output_tokens": result_usage.get("outputTokens", result_usage.get("output_tokens", 0)),
            }
    except asyncio.CancelledError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        raise
    except Exception as exc:
        log.warning("%s request did not complete (%s)", label, type(exc).__name__)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        await stderr_task

    success = failure_code is None and status in {"end_turn", "completed", "success"}
    result = SimpleNamespace(
        session_id=conversation_id, is_error=not success, subtype=status or "error",
        usage=usage, num_turns=turns,
        duration_ms=round((time.monotonic() - started) * 1000), result=final_text, errors=[],
    )
    agent.usage.record(f"{provider}-{model}", result)
    if not success:
        if login_required:
            command_name = "/kimi_login" if provider == "kimi" else "/deepseek_login"
            return result, f"⚠️ {label} ещё не авторизован. Выполни {command_name} для входа в аккаунт."
        return result, f"⚠️ {label} не завершил запрос. Проверь доступ аккаунта и попробуй ещё раз."
    return result, final_text.strip() or "Готово."
