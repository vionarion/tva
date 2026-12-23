"""Google Antigravity provider: runs through its ACP server using personal OAuth only."""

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

ACP_IDLE_TIMEOUT = 900  # seconds of total silence from the Antigravity ACP server before the request is given up


async def run(
    agent, chat_id: int, content: list[dict], io, session_id: str | None, model: str,
    effort: str | None = None,
):
    """Run Google Antigravity through its ACP server using personal OAuth only."""
    binary = agent.antigravity_acp()
    if not binary:
        raise RuntimeError("Google Antigravity is not installed")

    prompt_parts = [b.get("text", "") for b in content if b.get("type") == "text"]
    if any(b.get("type") == "image" for b in content):
        prompt_parts.append("An attached image is saved at the path stated in the message; inspect it from the workspace if needed.")
    prompt = "\n\n".join(p for p in prompt_parts if p)
    if not session_id:
        prompt = f"{SYSTEM_PROMPT}\n\n{prompt}"
    started = time.monotonic()
    final_text = ""
    conversation_id = session_id
    usage: dict[str, Any] = {}
    turns = 0
    status = ""
    failure_detail = ""
    failed = False
    live = False  # session/load replays old tool calls; show only the current turn's

    # Do not pass the bot's .env to Google tooling. This provider is OAuth-only;
    # disabling G1 credits makes exhausted subscription quota stop the request.
    env = {
        "HOME": str(Path.home()),
        "GEMINI_HOME": str(Path.home() / ".gemini"),
        "ANTIGRAVITY_HARNESS_PATH": str(Path(binary).parent / "localharness_external"),
        "USER": os.environ.get("USER", "claude"),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
    }
    argv = [binary, "--uid="]

    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(agent.config.workspace_dir), env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024,
    )
    stderr_task = asyncio.create_task(proc.stderr.read())
    request_id = 0

    async def rpc(method: str, params: dict) -> dict:
        nonlocal request_id
        request_id += 1
        this_id = request_id
        payload = {"jsonrpc": "2.0", "id": this_id, "method": method, "params": params}
        proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()
        while True:
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=ACP_IDLE_TIMEOUT)
            except asyncio.TimeoutError:
                raise RuntimeError("Google Antigravity went silent")
            if not line:
                raise RuntimeError("Google Antigravity closed its ACP session")
            message = json.loads(line)
            if message.get("id") == this_id:
                if message.get("error"):
                    detail = str(message["error"].get("message", "")).lower()
                    if any(word in detail for word in ("auth", "login", "credential", "oauth")):
                        raise RuntimeError("Google account authentication required")
                    raise RuntimeError("Google Antigravity ACP request failed")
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
            elif kind == "tool_call" and live:
                title = update.get("title") or update.get("kind") or "действие агента"
                await io.progress(f"🔧 Google Antigravity: {str(title)[:140]}")
            return
        if method != "session/request_permission" or "id" not in message:
            if method and "id" in message:
                # Any other request (fs/*, terminal/*) would wait forever for an answer.
                reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not supported"}}
                proc.stdin.write((json.dumps(reply) + "\n").encode())
                await proc.stdin.drain()
            return
        options_list = params.get("options") or []
        selected = None
        for option in options_list:
            if option.get("kind") in {"allow_once", "allow_always"}:
                selected = option
                break
        if selected and (agent.config.confirm_commands or _serious_tool_call(params)):
            tool_call = params.get("toolCall") or {}
            title = tool_call.get("title") or tool_call.get("kind") or "действие Google Antigravity"
            if not await io.ask_approval(f"Разрешить действие Google Antigravity: {str(title)[:300]}?"):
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
            # This bot cannot present an interactive terminal login flow. The user must
            # complete Google OAuth separately before the ACP session can be created.
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "auth": {"terminal": False},
            },
        })
        # ACP advertises this as an agent-managed OAuth flow. Calling it here
        # lets Google reuse an existing personal login or report that setup is needed.
        try:
            await asyncio.wait_for(rpc("authenticate", {"methodId": "oauth-personal"}), timeout=30)
        except asyncio.TimeoutError:
            # Expired Google login: the server waits for a browser sign-in forever.
            raise RuntimeError("Google account authentication required")
        new_session = await rpc("session/new", {
            "cwd": str(agent.config.workspace_dir), "mcpServers": [],
        }) if not session_id else await rpc("session/load", {
            "sessionId": session_id, "cwd": str(agent.config.workspace_dir), "mcpServers": [],
        })
        conversation_id = new_session.get("sessionId") or session_id
        final_text = ""  # session/load replays earlier replies as message chunks
        live = True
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
        failed = True
        failure_detail = str(exc).lower()
        log.warning("Google Antigravity request did not complete (%s: %s)", type(exc).__name__, str(exc)[:200])
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        stderr = (await stderr_task).decode(errors="replace").lower()
        failure_detail = f"{failure_detail} {stderr}"

    success = not failed and status in {"end_turn", "completed", "success"}
    result = SimpleNamespace(
        session_id=conversation_id, is_error=not success, subtype=status or "error",
        usage=usage, num_turns=turns,
        duration_ms=round((time.monotonic() - started) * 1000), result=final_text, errors=[],
    )
    agent.usage.record(f"antigravity-{model}", result)
    if not success:
        if any(word in failure_detail for word in ("authentication required", "not authenticated", "oauth", "sign in")):
            return result, "⚠️ Google Antigravity установлен, но Google-вход ещё не выполнен. Нужна разовая авторизация Google на сервере; ключ API и платные кредиты отключены."
        return result, "⚠️ Google Antigravity не завершил запрос. Подписка исчерпала лимит или сервис временно недоступен; платные кредиты не использовались."
    return result, final_text.strip() or "Готово."
