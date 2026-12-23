"""Small JSON-file persistence for chat sessions, long-term memory and settings (the schedule is in schedule.py)."""

import contextvars
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


# Forum-topic key whose settings (provider, model, effort...) are in effect; None = the global ones.
settings_scope: contextvars.ContextVar[int | None] = contextvars.ContextVar("settings_scope", default=None)


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir

    # --- Codex thread id per chat (in CODEX_HOME) and other providers' sessions (Claude's in CLAUDE_CONFIG_DIR) ---
    @property
    def _sessions_path(self) -> Path:
        return self.data_dir / "sessions.json"

    @property
    def _provider_sessions_path(self) -> Path:
        return self.data_dir / "provider_sessions.json"

    def load_session(self, chat_id: int) -> str | None:
        return _read(self._sessions_path, {}).get(str(chat_id))

    def save_session(self, chat_id: int, session_id: str) -> None:
        sessions = _read(self._sessions_path, {})
        sessions[str(chat_id)] = session_id
        atomic_write_json(self._sessions_path, sessions)

    def clear_session(self, chat_id: int) -> None:
        sessions = _read(self._sessions_path, {})
        if sessions.pop(str(chat_id), None) is not None:
            atomic_write_json(self._sessions_path, sessions)

    # --- the one chat turn currently in flight, to resume it if a restart cuts it off ---
    @property
    def _pending_path(self) -> Path:
        return self.data_dir / "pending.json"

    def load_provider_session(self, chat_id: int, provider: str) -> str | None:
        return _read(self._provider_sessions_path, {}).get(provider, {}).get(str(chat_id))

    def save_provider_session(self, chat_id: int, provider: str, session_id: str) -> None:
        sessions = _read(self._provider_sessions_path, {})
        sessions.setdefault(provider, {})[str(chat_id)] = session_id
        atomic_write_json(self._provider_sessions_path, sessions)

    def clear_provider_sessions(self, chat_id: int, provider: str | None = None) -> None:
        """Forget the chat's sessions with every provider, or only with the given one."""
        sessions = _read(self._provider_sessions_path, {})
        changed = False
        for name, provider_sessions in sessions.items():
            if provider is None or name == provider:
                changed |= provider_sessions.pop(str(chat_id), None) is not None
        if changed:
            atomic_write_json(self._provider_sessions_path, sessions)

    @property
    def _openrouter_history_path(self) -> Path:
        return self.data_dir / "openrouter_history.json"

    def load_openrouter_history(self, chat_id: int) -> list[dict]:
        return _read(self._openrouter_history_path, {}).get(str(chat_id), [])

    def save_openrouter_history(self, chat_id: int, messages: list[dict]) -> None:
        histories = _read(self._openrouter_history_path, {})
        histories[str(chat_id)] = messages
        atomic_write_json(self._openrouter_history_path, histories)

    def clear_openrouter_history(self, chat_id: int) -> None:
        histories = _read(self._openrouter_history_path, {})
        if histories.pop(str(chat_id), None) is not None:
            atomic_write_json(self._openrouter_history_path, histories)

    def save_pending(
        self, chat_id: int, text: str, session_id: str | None, attempt: int, provider: str = "codex"
    ) -> None:
        atomic_write_json(self._pending_path, {
            "chat_id": chat_id, "text": text, "session_id": session_id,
            "attempt": attempt, "self_update": False, "provider": provider,
        })

    def clear_pending(self) -> None:
        try:
            self._pending_path.unlink()
        except FileNotFoundError:
            pass

    def load_pending(self) -> dict | None:
        return _read(self._pending_path, None)

    def mark_pending_self_update(self) -> None:
        pending = self.load_pending()
        if pending:
            pending["self_update"] = True
            atomic_write_json(self._pending_path, pending)

    # --- fallback mode per chat: its own session and a log of what happened there ---
    @property
    def _fallback_path(self) -> Path:
        return self.data_dir / "fallback.json"

    def load_fallback(self, chat_id: int) -> dict:
        return _read(self._fallback_path, {}).get(str(chat_id), {})

    def save_fallback(self, chat_id: int, state: dict | None) -> None:
        states = _read(self._fallback_path, {})
        if state:
            states[str(chat_id)] = state
        else:
            states.pop(str(chat_id), None)
        atomic_write_json(self._fallback_path, states)

    # --- long-term memory (shared across chats) ---
    @property
    def _memory_path(self) -> Path:
        return self.data_dir / "memory.json"

    def load_memory(self) -> dict[str, str]:
        return _read(self._memory_path, {})

    def save_memory(self, memory: dict[str, str]) -> None:
        atomic_write_json(self._memory_path, memory)

    # --- private topics ("private": true in the topic's settings): own SQLite base, other chats don't see it ---
    def is_private(self, chat_id: int | None) -> bool:
        if not chat_id:
            return False
        return bool(_read(self._settings_path, {}).get("topics", {}).get(str(chat_id), {}).get("private"))

    def private_db(self, chat_id: int) -> sqlite3.Connection:
        """The topic's base (data/private/<topic>.db): memory here, its chat history in history.py."""
        folder = self.data_dir / "private"
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / f"{chat_id}.db"
        conn = sqlite3.connect(path, check_same_thread=False)
        os.chmod(path, 0o600)
        conn.execute("CREATE TABLE IF NOT EXISTS memory (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS history USING fts5(time, chat_id, role, source, text)")
        conn.commit()
        return conn

    def load_private_memory(self, chat_id: int) -> dict[str, str]:
        with closing(self.private_db(chat_id)) as conn:
            return dict(conn.execute("SELECT key, value FROM memory ORDER BY rowid").fetchall())

    def save_private_memory(self, chat_id: int, memory: dict[str, str]) -> None:
        with closing(self.private_db(chat_id)) as conn, conn:
            conn.execute("DELETE FROM memory")
            conn.executemany("INSERT INTO memory (key, value) VALUES (?, ?)", list(memory.items()))

    # --- runtime settings changed from Telegram (/model, /effort) ---
    @property
    def _settings_path(self) -> Path:
        return self.data_dir / "settings.json"

    def load_settings(self) -> dict:
        """Global settings; inside a forum topic the topic's own overrides are laid over them."""
        base = _read(self._settings_path, {})
        topic = base.get("topics", {}).get(str(settings_scope.get()), {}) if settings_scope.get() else {}
        return {**{k: v for k, v in base.items() if k != "topics"}, **topic} if topic else base

    def save_settings(self, settings: dict) -> None:
        scope = settings_scope.get()
        if not scope:
            atomic_write_json(self._settings_path, settings)
            return
        base = _read(self._settings_path, {})  # in a topic only the values that differ from the global ones are kept
        diff = {k: v for k, v in settings.items() if k != "topics" and base.get(k) != v}
        base.setdefault("topics", {})[str(scope)] = diff
        atomic_write_json(self._settings_path, base)
