"""Searchable log of past conversations and reports (data/history.db, SQLite FTS5), so the
agent can look things up when the user refers to something not in its current context or memory.
Private topics keep their history in their own base (Store.private_db), out of the common search.
"""

import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

# Same patterns the nightly backup redacts: Telegram bot tokens and Anthropic API keys.
TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]+|[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}")


def _mask(text: str) -> str:
    return TOKEN_RE.sub("[REDACTED]", text)


class History:
    def __init__(self, data_dir: Path, tz, store=None):
        self.tz = tz
        self.store = store
        self.path = data_dir / "history.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        os.chmod(self.path, 0o600)  # chat transcripts, including personal details: owner-only
        self._conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS history USING fts5(time, chat_id, role, source, text)"
        )
        self._conn.commit()
        self._private: dict[int, sqlite3.Connection] = {}

    def _conn_for(self, chat_id: int | None) -> sqlite3.Connection:
        if not (self.store and chat_id and self.store.is_private(int(chat_id))):
            return self._conn
        chat_id = int(chat_id)
        if chat_id not in self._private:
            self._private[chat_id] = self.store.private_db(chat_id)
        return self._private[chat_id]

    def log(self, chat_id: int, role: str, source: str, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        conn = self._conn_for(chat_id)
        conn.execute(
            "INSERT INTO history (time, chat_id, role, source, text) VALUES (?, ?, ?, ?, ?)",
            (datetime.now(self.tz).isoformat(timespec="seconds"), str(chat_id), role, source, _mask(text)),
        )
        conn.commit()

    def recent(self, chat_id: int, limit: int) -> list[tuple[str, str, str]]:
        """The chat's latest live exchanges as (time, role, text), oldest first."""
        rows = self._conn_for(chat_id).execute(
            "SELECT time, role, text FROM history WHERE chat_id = ? AND source = 'chat' ORDER BY rowid DESC LIMIT ?",
            (str(chat_id), limit),
        ).fetchall()
        return rows[::-1]

    def search(self, query: str, limit: int = 10, chat_id: int | None = None) -> list[dict]:
        """A private topic searches its own base first, then the common one; other chats never see it."""
        conns = [self._conn_for(chat_id), self._conn] if chat_id else [self._conn]
        hits: list[dict] = []
        for conn in dict.fromkeys(conns):
            hits += self._search(conn, query, limit - len(hits))
            if len(hits) >= limit:
                break
        return hits

    @staticmethod
    def _search(conn: sqlite3.Connection, query: str, limit: int) -> list[dict]:
        sql = (
            "SELECT time, role, source, snippet(history, 4, '[', ']', '…', 12) "
            "FROM history WHERE history MATCH ? ORDER BY rank LIMIT ?"
        )
        try:
            rows = conn.execute(sql, (query, limit)).fetchall()
        except sqlite3.OperationalError:
            # The query wasn't valid FTS5 syntax (stray quotes/operators); treat it as one phrase.
            safe = '"' + query.replace('"', '""') + '"'
            rows = conn.execute(sql, (safe, limit)).fetchall()
        return [{"time": t, "role": r, "source": s, "text": sn} for t, r, s, sn in rows]
