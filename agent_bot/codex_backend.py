"""Small async host for Codex app-server with the bot's client-side tools.

Dynamic tools are an app-server experimental API. They keep Telegram-owned actions
inside this process while Codex handles the reasoning and native workspace tools.
"""

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)
APP_SERVER_LINE_LIMIT = 64 * 1024 * 1024  # large JSON events can contain full file/tool output


class CodexAppServer:
    def __init__(self, codex_home: Path | None = None):
        binary = os.environ.get("CODEX_BIN") or shutil.which("codex")
        if not binary:
            raise RuntimeError("Codex CLI is missing. Install the bot requirements first.")
        env = os.environ.copy()
        if codex_home:
            env["CODEX_HOME"] = str(codex_home)
        self.proc = None
        self.binary = binary
        self.env = env
        self._next_id = 0

    async def __aenter__(self):
        self.proc = await asyncio.create_subprocess_exec(
            self.binary,
            "app-server", "--listen", "stdio://",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=self.env, limit=APP_SERVER_LINE_LIMIT,
        )
        await self.rpc("initialize", {
            "clientInfo": {"name": "telegram-voice-agent", "title": "Telegram Voice Agent", "version": "1"},
            "capabilities": {"experimentalApi": True},
        })
        await self.notify("initialized")
        return self

    async def __aexit__(self, *_):
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()

    async def notify(self, method: str, params: dict | None = None):
        await self._write({"method": method, "params": params or {}})

    async def rpc(self, method: str, params: dict, *, on_message=None):
        self._next_id += 1
        request_id = self._next_id
        await self._write({"id": request_id, "method": method, "params": params})
        while True:
            msg = await self._read()
            if msg.get("id") == request_id:
                if "error" in msg:
                    raise RuntimeError(f"Codex {method}: {msg['error'].get('message', msg['error'])}")
                return msg.get("result", {})
            await self._dispatch(msg, on_message)

    async def until_turn_done(self, thread_id: str, turn_id: str, on_message):
        while True:
            msg = await self._read()
            if msg.get("method") == "turn/completed":
                p = msg.get("params", {})
                turn = p.get("turn", {})
                if p.get("threadId") == thread_id and turn.get("id") == turn_id:
                    return turn
            await self._dispatch(msg, on_message)

    async def _dispatch(self, msg: dict, on_message):
        method = msg.get("method")
        if not method:
            return
        if method == "item/tool/call" and on_message:
            p = msg.get("params", {})
            try:
                output = await on_message("tool", p)
                result = {"contentItems": [{"type": "inputText", "text": str(output[0])}], "success": not output[1]}
            except Exception as e:
                result = {"contentItems": [{"type": "inputText", "text": f"Tool failed: {e}"}], "success": False}
            await self._write({"id": msg["id"], "result": result})
            return
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            approved = await on_message("approval", msg.get("params", {})) if on_message else False
            decision = "accept" if approved else "decline"
            await self._write({"id": msg["id"], "result": {"decision": decision}})
            return
        if method == "item/permissions/requestApproval":
            await self._write({"id": msg["id"], "result": {"decision": "decline"}})
            return
        if on_message:
            await on_message("event", msg)
        if "id" in msg:
            await self._write({
                "id": msg["id"],
                "error": {"code": -32601, "message": f"Unsupported Codex request: {method}"},
            })

    async def _write(self, message: dict):
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("Codex app-server is not running")
        self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def _read(self) -> dict:
        if not self.proc or not self.proc.stdout:
            raise RuntimeError("Codex app-server is not running")
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                raise RuntimeError("Codex app-server stopped. Check ChatGPT sign-in with `codex login status`.")
            if not line.lstrip().startswith(b"{"):
                log.warning("Ignoring non-JSON output from Codex app-server (%d bytes)", len(line))
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError as e:
                raise RuntimeError("Codex app-server returned invalid JSON") from e


def app_tools(specs: list[dict]) -> list[dict]:
    return [{
        "type": "function", "name": s["name"], "description": s["description"],
        "inputSchema": s["input_schema"], "deferLoading": False,
    } for s in specs]
