"""Agnes's memory: one SQLite file that outlives every model she is ever given.

Three things are kept, all as plain text:

* conversations and their messages, exactly as they happened
* facts: short statements about the person she works for

Nothing here depends on a model. Facts were *written* by a model reading the
conversations, but the conversations stay, so a better model can re-read them later.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Applied in order, once each; the database remembers how far it has got
# (PRAGMA user_version). To change the schema, append a new entry, never edit an old one.
MIGRATIONS = [
    """
    CREATE TABLE conversations (
        id          TEXT PRIMARY KEY,
        title       TEXT,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    CREATE TABLE messages (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        role            TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
        content         TEXT NOT NULL,
        model           TEXT,                        -- which model wrote an assistant message
        created_at      TEXT NOT NULL,
        digested        INTEGER NOT NULL DEFAULT 0   -- user messages: 1 once mined for facts
    );
    CREATE INDEX messages_by_conversation ON messages (conversation_id, id);
    CREATE INDEX messages_undigested ON messages (digested, id) WHERE role = 'user';
    CREATE TABLE facts (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        text        TEXT NOT NULL,
        source      TEXT NOT NULL,                   -- 'you' (told directly) or 'chat' (picked up)
        message_id  INTEGER REFERENCES messages(id) ON DELETE SET NULL,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    """,
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    def _migrate(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            self.db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")

    def close(self) -> None:
        self.db.close()

    def _rows(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, params)]

    def _row(self, sql: str, params: tuple = ()) -> dict | None:
        row = self.db.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        cursor = self.db.execute(sql, params)
        self.db.commit()
        return cursor

    # --- conversations ---------------------------------------------------------

    def create_conversation(self) -> str:
        conversation_id = uuid.uuid4().hex[:12]
        now = now_iso()
        self._write(
            "INSERT INTO conversations (id, created_at, updated_at) VALUES (?, ?, ?)",
            (conversation_id, now, now),
        )
        return conversation_id

    def conversation(self, conversation_id: str) -> dict | None:
        return self._row("SELECT * FROM conversations WHERE id = ?", (conversation_id,))

    def conversations(self, limit: int = 20) -> list[dict]:
        """Most recently active first, with how many messages each holds."""
        return self._rows(
            """
            SELECT c.*, COUNT(m.id) AS messages
            FROM conversations c LEFT JOIN messages m ON m.conversation_id = c.id
            GROUP BY c.id ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?
            """,
            (limit,),
        )

    def delete_conversation(self, conversation_id: str) -> bool:
        return self._write("DELETE FROM conversations WHERE id = ?", (conversation_id,)).rowcount > 0

    # --- messages --------------------------------------------------------------

    def add_message(
        self, conversation_id: str, role: str, content: str, model: str | None = None
    ) -> dict:
        now = now_iso()
        cursor = self.db.execute(
            "INSERT INTO messages (conversation_id, role, content, model, created_at) VALUES (?, ?, ?, ?, ?)",
            (conversation_id, role, content, model, now),
        )
        # The first thing said names the conversation.
        self.db.execute(
            "UPDATE conversations SET updated_at = ?, title = COALESCE(title, ?) WHERE id = ?",
            (now, " ".join(content.split())[:80] if role == "user" else None, conversation_id),
        )
        self.db.commit()
        return self._row("SELECT * FROM messages WHERE id = ?", (cursor.lastrowid,))

    def messages(self, conversation_id: str, limit: int | None = None) -> list[dict]:
        """A conversation's messages, oldest first. ``limit`` keeps only the most recent."""
        rows = self._rows(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?",
            (conversation_id, -1 if limit is None else limit),
        )
        return rows[::-1]

    def undigested(self, limit: int = 20) -> list[dict]:
        """User messages not yet mined for facts, oldest first.

        Each comes with ``before``: what Agnes said just before it, since "Osaka"
        only means something next to "where did you grow up?".
        """
        rows = self._rows(
            "SELECT * FROM messages WHERE role = 'user' AND digested = 0 ORDER BY id LIMIT ?", (limit,)
        )
        for row in rows:
            previous = self._row(
                "SELECT content FROM messages WHERE conversation_id = ? AND id < ? AND role = 'assistant' "
                "ORDER BY id DESC LIMIT 1",
                (row["conversation_id"], row["id"]),
            )
            row["before"] = previous["content"] if previous else None
        return rows

    def mark_digested(self, message_id: int) -> None:
        self._write("UPDATE messages SET digested = 1 WHERE id = ?", (message_id,))

    def count_undigested(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM messages WHERE role = 'user' AND digested = 0"
        ).fetchone()[0]

    # --- facts -----------------------------------------------------------------

    def facts(self) -> list[dict]:
        return self._rows("SELECT * FROM facts ORDER BY id")

    def fact(self, fact_id: int) -> dict | None:
        return self._row("SELECT * FROM facts WHERE id = ?", (fact_id,))

    def add_fact(self, text: str, source: str = "you", message_id: int | None = None) -> dict:
        now = now_iso()
        cursor = self._write(
            "INSERT INTO facts (text, source, message_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (text.strip(), source, message_id, now, now),
        )
        return self.fact(cursor.lastrowid)

    def update_fact(self, fact_id: int, text: str) -> bool:
        cursor = self._write(
            "UPDATE facts SET text = ?, updated_at = ? WHERE id = ?", (text.strip(), now_iso(), fact_id)
        )
        return cursor.rowcount > 0

    def delete_fact(self, fact_id: int) -> bool:
        return self._write("DELETE FROM facts WHERE id = ?", (fact_id,)).rowcount > 0
