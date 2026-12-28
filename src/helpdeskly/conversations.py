"""Where the conversations with customers are kept, so they can go on another day."""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry

# Conversations hold the customers' personal data, so they are kept no longer
# than a customer may take to come back about the same question.
KEEP_CONVERSATIONS_DAYS = 30
# Nobody says goodbye on a web page, so a conversation ends when the customer
# has written nothing for this long.
CONVERSATION_ENDS_AFTER_MINUTES = 60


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
        with self._conn:
            rows = self._conn.execute(
                "SELECT entry FROM conversation_entries "
                "WHERE project_key = ? AND session_id = ? AND subpath = ? "
                "ORDER BY id",
                (key["project_key"], key["session_id"], key.get("subpath", "")),
            ).fetchall()
        return [json.loads(row["entry"]) for row in rows] or None


@dataclass(frozen=True)
class ConversationState:
    """What Helpdeskly must remember of a conversation besides what was said.

    The tokens it took after the last reply say when to summarize it, and
    policy_sent whether the returns policy is still in it, because a summary
    leaves it out.
    """

    context_tokens: int = 0
    policy_sent: bool = False


def load_state(conn: sqlite3.Connection, conversation_id: str) -> ConversationState:
    """Read the state of a conversation, which is empty when none was saved."""
    with conn:
        row = conn.execute(
            "SELECT context_tokens, policy_sent FROM conversation_states "
            "WHERE session_id = ?",
            (conversation_id,),
        ).fetchone()
    if row is None:
        return ConversationState()
    return ConversationState(row["context_tokens"], bool(row["policy_sent"]))


def save_state(
    conn: sqlite3.Connection, conversation_id: str, state: ConversationState
) -> None:
    """Save the state of a conversation, in place of the one it had."""
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO conversation_states "
            "(session_id, context_tokens, policy_sent) VALUES (?, ?, ?)",
            (conversation_id, state.context_tokens, state.policy_sent),
        )


def add_email(
    conn: sqlite3.Connection, conversation_id: str, email: str, limit: int
) -> bool:
    """Count an email address the conversation uses, and tell if it is within the limit.

    An address already counted is always within it. One past the limit is
    not kept. It all happens in one transaction that starts by writing, so
    two calls at once cannot both use the last place.
    """
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO conversation_emails (session_id, email) "
            "VALUES (?, ?)",
            (conversation_id, email),
        )
        [used] = conn.execute(
            "SELECT COUNT(*) FROM conversation_emails WHERE session_id = ?",
            (conversation_id,),
        ).fetchone()
        if used > limit:
            conn.rollback()
    return used <= limit


def conversation_exists(conn: sqlite3.Connection, conversation_id: str) -> bool:
    """Tell whether the shop still keeps the conversation with this id."""
    with conn:
        row = conn.execute(
            "SELECT 1 FROM conversation_entries WHERE session_id = ? LIMIT 1",
            (conversation_id,),
        ).fetchone()
    return row is not None


def web_conversation(
    conn: sqlite3.Connection, conversation_id: str
) -> list[dict[str, Any]]:
    """What was said on the chat page: each message with its reply, None without one."""
    with conn:
        rows = conn.execute(
            "SELECT question, reply FROM web_messages WHERE session_id = ? ORDER BY id",
            (conversation_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def messages_in_last_hour(conn: sqlite3.Connection, conversation_id: str) -> int:
    """Count what the customer wrote on the chat page in the last hour."""
    with conn:
        [count] = conn.execute(
            "SELECT COUNT(*) FROM web_messages "
            "WHERE session_id = ? AND stored_at >= datetime('now', '-1 hour')",
            (conversation_id,),
        ).fetchone()
    return count


def forget_old_conversations(conn: sqlite3.Connection) -> int:
    """Delete the conversations untouched for KEEP_CONVERSATIONS_DAYS, and count them.

    A conversation is as old as the last thing kept of it, so one that a
    customer keeps coming back to is kept whole, with its first messages and
    every email address it used. That also covers the ones of which only the
    email addresses, what the page shows or a handoff were kept. A
    conversation with a question that waits for the team is kept until a
    person answers it, however old it is.
    """
    with conn:
        old = conn.execute(
            "SELECT session_id FROM ("
            "SELECT session_id, stored_at FROM conversation_entries "
            "UNION ALL SELECT session_id, stored_at FROM conversation_emails "
            "UNION ALL SELECT session_id, stored_at FROM web_messages "
            "UNION ALL SELECT session_id, answered_at FROM handoffs"
            ") WHERE session_id NOT IN "
            "(SELECT session_id FROM handoffs WHERE answered_at IS NULL) "
            "GROUP BY session_id HAVING MAX(stored_at) < datetime('now', ?)",
            (f"-{KEEP_CONVERSATIONS_DAYS} days",),
        ).fetchall()
        for table in (
            "conversation_entries",
            "conversation_states",
            "conversation_emails",
            "web_messages",
            "web_tickets",
            "handoffs",
        ):
            conn.executemany(
                f"DELETE FROM {table} WHERE session_id = ?",
                [(row["session_id"],) for row in old],
            )
    return len(old)