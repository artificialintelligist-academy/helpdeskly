"""Where the conversations with customers are kept, so they can go on another day."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry
from psycopg.types.json import Json

from helpdeskly.db.storage import Connection, Database, Lock, one_at_a_time

# Conversations hold the customers' personal data, so they are kept no longer
# than a customer may take to come back about the same question.
KEEP_CONVERSATIONS_DAYS = 30
# Nobody says goodbye on a web page, so a conversation ends when the customer
# has written nothing for this long.
CONVERSATION_ENDS_AFTER_MINUTES = 60
PROJECT = "helpdeskly"


class ConversationStore(SessionStore):
    """Keep each conversation of the Agent SDK in the shop's database.

    Claude Code writes every conversation it holds to a file of its own, and
    the SDK hands each new piece of it to append. To go on with a
    conversation, the SDK asks load for all of it and gives it back to
    Claude Code. The pieces are kept as the SDK gives them, in the same
    order, and a piece the SDK sends twice after a failed attempt is kept
    once.

    The SDK names the project of a conversation after the folder Claude works
    in, which is another one in the sandbox or on another computer. They all
    share the shop's database, so here every conversation is of the same
    project. With None, the store keeps the SDK's name.

    It works in threads of its own. When the database is away, the SDK tries
    several times to save each piece, and the chat page must not stop for it.

    With may_save, each piece and each state are saved only while it says yes,
    in the same transaction. A copy of the page whose message was taken by
    another one must not add its half of a reply to the conversation.
    """

    def __init__(
        self,
        db: Database,
        project: str | None = PROJECT,
        may_save: Callable[[Connection], bool] = lambda conn: True,
    ) -> None:
        self._db = db
        self._project = project
        self._may_save = may_save

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        await asyncio.to_thread(self._append, key, entries)

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        return await asyncio.to_thread(self._load, key)

    def _append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        with self._db.connection() as conn, conn.cursor() as cursor:
            if not self._may_save(conn):
                return
            cursor.executemany(
                "INSERT INTO conversation_entries "
                "(project_key, session_id, subpath, uuid, entry) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [
                    (
                        self._project or key["project_key"],
                        key["session_id"],
                        key.get("subpath", ""),
                        entry.get("uuid"),
                        Json(entry),
                    )
                    for entry in entries
                ],
            )

    def save_state(self, conversation_id: str, state: ConversationState) -> None:
        """Save the state of a conversation, in place of the one it had."""
        with self._db.connection() as conn:
            if not self._may_save(conn):
                return
            conn.execute(
                "INSERT INTO conversation_states "
                "(session_id, context_tokens, policy_sent) VALUES (%s, %s, %s) "
                "ON CONFLICT (session_id) DO UPDATE SET "
                "context_tokens = excluded.context_tokens, "
                "policy_sent = excluded.policy_sent",
                (conversation_id, state.context_tokens, state.policy_sent),
            )

    def _load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT entry FROM conversation_entries "
                "WHERE project_key = %s AND session_id = %s AND subpath = %s "
                "ORDER BY id",
                (
                    self._project or key["project_key"],
                    key["session_id"],
                    key.get("subpath", ""),
                ),
            ).fetchall()
        return [row["entry"] for row in rows] or None


@dataclass(frozen=True)
class ConversationState:
    """What Helpdeskly must remember of a conversation besides what was said.

    The tokens it took after the last reply say when to summarize it, and
    policy_sent whether the returns policy is still in it, because a summary
    leaves it out.
    """

    context_tokens: int = 0
    policy_sent: bool = False


def load_state(db: Database, conversation_id: str) -> ConversationState:
    """Read the state of a conversation, which is empty when none was saved."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT context_tokens, policy_sent FROM conversation_states "
            "WHERE session_id = %s",
            (conversation_id,),
        ).fetchone()
    if row is None:
        return ConversationState()
    return ConversationState(row["context_tokens"], row["policy_sent"])


def add_email(db: Database, conversation_id: str, email: str, limit: int) -> bool:
    """Count an email address the conversation uses, and tell if it is within the limit.

    An address already counted is always within it. One past the limit is
    not kept. It all happens in one transaction, one call at a time, so two
    of them cannot both use the last place.
    """
    with db.connection() as conn:
        one_at_a_time(conn, Lock.CONVERSATION_EMAILS)
        conn.execute(
            "INSERT INTO conversation_emails (session_id, email) "
            "VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (conversation_id, email),
        )
        used = conn.execute(
            "SELECT COUNT(*) AS used FROM conversation_emails WHERE session_id = %s",
            (conversation_id,),
        ).fetchone()["used"]
        if used > limit:
            conn.rollback()
    return used <= limit


def conversation_exists(db: Database, conversation_id: str) -> bool:
    """Tell whether the shop still keeps the conversation with this id."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM conversation_entries WHERE session_id = %s LIMIT 1",
            (conversation_id,),
        ).fetchone()
    return row is not None


def web_conversation(db: Database, conversation_id: str) -> list[dict[str, Any]]:
    """What was said on the chat page: each message with its reply, None without one."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT question, reply FROM web_messages WHERE session_id = %s ORDER BY id",
            (conversation_id,),
        ).fetchall()
    return rows


def page_of(db: Database, conversation_id: str) -> tuple[list[dict[str, Any]], bool]:
    """What the chat page shows, and whether a message still waits for its reply.

    Both are read at once. If the reply were saved between two reads, the page
    would tell the customer that there is none.
    """
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT question, reply, message_id IS NOT NULL AS waits "
            "FROM web_messages LEFT JOIN unanswered_messages ON message_id = id "
            "WHERE web_messages.session_id = %s ORDER BY id",
            (conversation_id,),
        ).fetchall()
    # A list, so that every row loses its mark and not only the first ones.
    return rows, any([row.pop("waits") for row in rows])


def messages_in_last_hour(db: Database, conversation_id: str) -> int:
    """Count what the customer wrote on the chat page in the last hour."""
    with db.connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS messages FROM web_messages "
            "WHERE session_id = %s AND stored_at >= now() - interval '1 hour'",
            (conversation_id,),
        ).fetchone()["messages"]


def forget_old_conversations(db: Database) -> int:
    """Delete the conversations untouched for KEEP_CONVERSATIONS_DAYS, and count them.

    A conversation is as old as the last thing kept of it, so one that a
    customer keeps coming back to is kept whole, with its first messages and
    every email address it used. That also covers the ones of which only the
    email addresses, what the page shows or a handoff were kept. A
    conversation with a question that waits for the team is kept until a
    person answers it, however old it is.

    Nobody writes in these tables until it ends, or what a customer sends
    between the search and the deletion would be deleted too. Reading goes on.
    """
    with db.connection() as conn:
        conn.execute(
            "LOCK TABLE conversation_entries, conversation_emails, web_messages, "
            "handoffs IN SHARE ROW EXCLUSIVE MODE"
        )
        old = conn.execute(
            "SELECT session_id FROM ("
            "SELECT session_id, stored_at FROM conversation_entries "
            "UNION ALL SELECT session_id, stored_at FROM conversation_emails "
            "UNION ALL SELECT session_id, stored_at FROM web_messages "
            "UNION ALL SELECT session_id, answered_at FROM handoffs"
            ") AS kept WHERE session_id NOT IN "
            "(SELECT session_id FROM handoffs WHERE answered_at IS NULL) "
            "GROUP BY session_id "
            "HAVING MAX(stored_at) < now() - make_interval(days => %s)",
            (KEEP_CONVERSATIONS_DAYS,),
        ).fetchall()
        old_ids = [row["session_id"] for row in old]
        for table in (
            "conversation_entries",
            "conversation_states",
            "conversation_emails",
            "web_messages",
            "web_tickets",
            "handoffs",
        ):
            conn.execute(f"DELETE FROM {table} WHERE session_id = ANY(%s)", (old_ids,))
    return len(old_ids)