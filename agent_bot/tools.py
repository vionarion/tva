"""Bot-specific tools: long-term memory, sending files, the schedule and history search.

Codex gets them as client-side dynamic tools; Claude Code gets them as an in-process MCP server.
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server
from claude_agent_sdk.types import McpSdkServerConfig

from .history import History
from .schedule import Schedule, describe
from .storage import Store

MCP_SERVER_NAME = "bot"
MAX_SEND_BYTES = 50 * 1024 * 1024  # Telegram bot upload limit
BACKGROUND_DEPARTMENT = "background"  # office/departments/<this>: long chat tasks handed off by run_in_background


class ChatIO(Protocol):
    """What the agent needs from the Telegram side for one chat."""

    async def notify(self, text: str) -> None: ...
    async def progress(self, line: str) -> None: ...
    async def react(self, emoji: str) -> None: ...
    async def ask_approval(self, command: str) -> bool: ...
    async def send_file(self, path: Path, caption: str) -> None: ...
    async def flash_card(self, question: str, answer: str, seconds: int, hint: str) -> None: ...


CUSTOM_TOOLS = [
    {
        "name": "remember",
        "description": (
            "Save or update a long-term fact about the user (preferences, people, projects, "
            "server details...). Persisted across conversations and restarts. Reuse the same "
            "key to update a fact."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Short snake_case identifier, e.g. 'wife_name'."},
                "value": {"type": "string", "description": "The fact to remember."},
            },
            "required": ["key", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "forget",
        "description": "Delete a long-term memory fact by key.",
        "input_schema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_file",
        "description": (
            "Send a file from the server to the user in Telegram (a report, a script, a log, an "
            "image, a zip...). Use an absolute path or one relative to the workspace. Max 50 MB."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "caption": {"type": "string", "description": "Short caption, or empty string."},
            },
            "required": ["path", "caption"],
            "additionalProperties": False,
        },
    },
    {
        "name": "flash_card",
        "description": (
            "Memorisation drill card: one message with 'question' on top and 'answer' (e.g. a model "
            "answer) below. After 'seconds' the message is edited so only the question remains and "
            "'hint' (e.g. 'answer in your own words') is sent as a new message; the user answers "
            "from memory, then you grade the answer. Returns "
            "immediately; the edit happens later in the background. After calling it, keep your own "
            "reply minimal so the answer is not repeated in the chat."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Stays visible."},
                "answer": {"type": "string", "description": "Shown, then removed from the message."},
                "seconds": {"type": "number", "description": "How long to show the answer, 10-3600 (e.g. 300)."},
                "hint": {"type": "string", "description": "Sent when the answer is hidden, or empty string."},
            },
            "required": ["question", "answer", "seconds", "hint"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_reminder",
        "description": (
            "Schedule a Telegram message to the user at a future time, or a recurring job. Use 'at' "
            "as a local ISO-8601 datetime (e.g. 2026-10-21T09:00:00) in the user's timezone, "
            "'in_minutes' for relative times, or 'cron' (crontab syntax, e.g. '0 8 * * 1-5') for "
            "recurring jobs; use 0 or empty string for the unused ones. 'repeat_every_minutes' "
            "repeats at a fixed interval. mode 'notify' just sends the text; mode 'agent_task' "
            "wakes you up at that time to carry out the text as an instruction (e.g. 'check disk "
            "space and report') and send the result. With a 'department' (a folder name under "
            "office/departments), an agent_task runs as that department's own agent in a separate "
            "session, so it does not block this chat. Everything lives in office/schedule.db."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "What to tell the user when it fires."},
                "at": {"type": "string", "description": "Local ISO datetime, or empty string."},
                "in_minutes": {"type": "number", "description": "Minutes from now, or 0."},
                "repeat_every_minutes": {"type": "number", "description": "0 for a one-off reminder."},
                "cron": {"type": "string", "description": "Crontab expression, or empty string."},
                "mode": {"type": "string", "enum": ["notify", "agent_task"]},
                "department": {"type": "string", "description": "Department folder name, or empty string."},
            },
            "required": ["text", "at", "in_minutes", "repeat_every_minutes", "cron", "mode", "department"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_in_background",
        "description": (
            "Hand a long task (many steps, several minutes or more) to a background agent so this chat "
            "stays free. It starts within half a minute in a fresh session WITHOUT this conversation, "
            "so 'task' must be self-contained: goal, all details, paths, what the user already decided. "
            "The user gets its report as a separate message when it is done. It runs on a cheaper model "
            "and works until the task reaches a natural stopping point (a safety cap of ~200 steps only "
            "guards against loops). Say clearly what 'done' means and how deep to go. Do not use it for small things you can do in a few steps. "
            "After calling this, briefly tell the user it is running in the background and stop."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "A few words for the user, in their language."},
                "task": {"type": "string", "description": "Complete, self-contained instructions."},
            },
            "required": ["title", "task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_history",
        "description": (
            "Search past conversations, background tasks and department reports (everything said "
            "in this chat before, including turns no longer in the current context). Use when the "
            "user refers to something discussed earlier that isn't in memory or in this session."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords to search for."},
                "limit": {"type": "number", "description": "Max results, default 10."},
            },
            "required": ["query", "limit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_reminders",
        "description": "List the schedule: reminders, department agents and scripts, with ids and last run.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "cancel_reminder",
        "description": "Delete a reminder or scheduled job by id.",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
]


class ToolBox:
    def __init__(
        self,
        store: Store,
        workspace: Path,
        tz,
        schedule: Schedule,
        history: History,
    ):
        self.store = store
        self.workspace = workspace
        self.tz = tz
        self.schedule = schedule
        self.history = history

    def _load_memory(self, chat_id: int) -> dict[str, str]:
        """A private topic's own memory, otherwise the common one."""
        if self.store.is_private(chat_id):
            return self.store.load_private_memory(chat_id)
        return self.store.load_memory()

    def _save_memory(self, chat_id: int, memory: dict[str, str]) -> None:
        if self.store.is_private(chat_id):
            self.store.save_private_memory(chat_id, memory)
        else:
            self.store.save_memory(memory)

    def server(self, chat_id: int, io: ChatIO, specs: list[dict] = CUSTOM_TOOLS) -> McpSdkServerConfig:
        """A Claude Code MCP server exposing the given tools, bound to one chat for one turn."""

        def make(spec: dict) -> SdkMcpTool:
            async def handler(args: dict) -> dict:
                text, is_error = await self.run(spec["name"], args, chat_id, io)
                return {"content": [{"type": "text", "text": text}], "is_error": is_error}

            return SdkMcpTool(
                name=spec["name"], description=spec["description"],
                input_schema=spec["input_schema"], handler=handler,
            )

        return create_sdk_mcp_server(MCP_SERVER_NAME, tools=[make(spec) for spec in specs])

    async def run(self, name: str, args: dict, chat_id: int, io: ChatIO) -> tuple[str, bool]:
        """Execute a tool call. Returns (result_text, is_error)."""
        try:
            match name:
                case "send_file":
                    path = (self.workspace / args["path"]).resolve()
                    if not path.is_file():
                        return f"No such file: {path}", True
                    if path.stat().st_size > MAX_SEND_BYTES:
                        return "File is larger than Telegram's 50 MB limit; compress or split it.", True
                    await io.send_file(path, args.get("caption", ""))
                    return f"Sent {path.name} to the user.", False
                case "flash_card":
                    seconds = int(min(max(float(args.get("seconds") or 300), 10), 3600))
                    await io.flash_card(args["question"], args["answer"], seconds, args.get("hint", ""))
                    return f"Shown; the answer will be hidden in {seconds} s.", False
                case "remember":
                    memory = self._load_memory(chat_id)
                    memory[args["key"]] = args["value"]
                    self._save_memory(chat_id, memory)
                    return f"Saved '{args['key']}'.", False
                case "forget":
                    memory = self._load_memory(chat_id)
                    if memory.pop(args["key"], None) is None:
                        return f"No memory with key '{args['key']}'.", True
                    self._save_memory(chat_id, memory)
                    return f"Forgot '{args['key']}'.", False
                case "set_reminder":
                    return await self._set_reminder(args, chat_id)
                case "run_in_background":
                    target = self.store.load_settings().get("background_chat") or chat_id
                    task = self.schedule.add(
                        target, "agent", args["task"], when=datetime.now(self.tz) + timedelta(seconds=1),
                        department=BACKGROUND_DEPARTMENT, name=f"🧵 {args['title']}",
                    )
                    return f"Background task {task['id']} starts within half a minute.", False
                case "search_history":
                    hits = self.history.search(args["query"], int(args.get("limit") or 10), chat_id)
                    if not hits:
                        return "No matches.", False
                    return "\n".join(f"[{h['time']} {h['source']}/{h['role']}] {h['text']}" for h in hits), False
                case "list_reminders":
                    tasks = self.schedule.tasks(chat_id)
                    return "\n".join(describe(t) for t in tasks) or "The schedule is empty.", False
                case "cancel_reminder":
                    ok = self.schedule.remove(args["id"])
                    return ("Deleted." if ok else "No task with that id."), not ok
                case _:
                    return f"Unknown tool: {name}", True
        except Exception as e:  # report tool failures back to the agent instead of crashing the turn
            return f"{type(e).__name__}: {e}", True

    async def _set_reminder(self, args: dict, chat_id: int) -> tuple[str, bool]:
        when = None
        if args.get("at"):
            when = datetime.fromisoformat(args["at"])
        elif args.get("in_minutes"):
            when = datetime.now(self.tz) + timedelta(minutes=float(args["in_minutes"]))
        try:
            task = self.schedule.add(
                chat_id,
                "agent" if args.get("mode") == "agent_task" else "notify",
                args["text"],
                when=when,
                cron=args.get("cron") or "",
                repeat_minutes=float(args.get("repeat_every_minutes") or 0),
                department=args.get("department") or "",
            )
        except ValueError as e:
            return str(e), True
        return f"Task {task['id']} scheduled, first run {task['next_run']}.", False
