"""Where the conversations with customers are kept, so they can go on another day."""

import json
import sqlite3

from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry

# Conversations hold the customers' personal data, so they are kept no longer
# than a customer may take to come back about the same question.
KEEP_CONVERSATIONS_DAYS = 30


class ConversationStore(SessionStore):
    """Keep each conversation of the Agent SDK in the shop's database.

    Claude Code writes every conversation it holds to a file of its own, and
    the SDK hands each new piece of it to append. To go on with a
    conversation, the SDK asks load for all of it and gives it back to
    Claude Code. The pieces are kept as the SDK gives them, in the same
    order, and a piece the SDK sends twice after a failed attempt is kept
    once.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO conversation_entries "
                "(project_key, session_id, subpath, uuid, entry) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        key["project_key"],
                        key["session_id"],
                        key.get("subpath", ""),
                        entry.get("uuid"),
                        json.dumps(entry),
                    )
                    for entry in entries
                ],
            )

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        rows = self._conn.execute(
            "SELECT entry FROM conversation_entries "
            "WHERE project_key = ? AND session_id = ? AND subpath = ? ORDER BY id",
            (key["project_key"], key["session_id"], key.get("subpath", "")),
        ).fetchall()
        return [json.loads(row["entry"]) for row in rows] or None


def conversation_exists(conn: sqlite3.Connection, conversation_id: str) -> bool:
    """Tell whether the shop still keeps the conversation with this id."""
    row = conn.execute(
        "SELECT 1 FROM conversation_entries WHERE session_id = ? LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return row is not None


def forget_old_conversations(conn: sqlite3.Connection) -> int:
    """Delete the conversations untouched for KEEP_CONVERSATIONS_DAYS, and count them.

    A conversation is as old as the last message added to it, so one that a
    customer keeps coming back to is kept.
    """
    with conn:
        old = [
            row["session_id"]
            for row in conn.execute(
                "SELECT session_id FROM conversation_entries GROUP BY session_id "
                "HAVING MAX(stored_at) < datetime('now', ?)",
                (f"-{KEEP_CONVERSATIONS_DAYS} days",),
            )
        ]
        conn.executemany(
            "DELETE FROM conversation_entries WHERE session_id = ?",
            [(session_id,) for session_id in old],
        )
    return len(old)