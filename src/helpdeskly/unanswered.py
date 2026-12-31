"""The messages of the chat page that wait for a reply, also after a restart."""

from dataclasses import dataclass

from helpdeskly.conversations import CONVERSATION_ENDS_AFTER_MINUTES
from helpdeskly.storage import Connection, Database

# A message that makes the server fall must not make it fall for ever.
MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class UnansweredMessage:
    """A message of a customer that Claude has to answer.

    waited is how many seconds ago the customer sent it, when it is one that
    was already waiting as the server started.
    """

    id: int
    conversation_id: str
    question: str
    waited: int = 0


def add_message(db: Database, conversation_id: str, question: str) -> UnansweredMessage:
    """Save what the customer wrote, and that it waits for a reply.

    Both are saved together, so no message can be taken and then forgotten.
    The last piece of the conversation so far is saved too, to know later
    which ones an unfinished reply added.
    """
    with db.connection() as conn:
        message_id = conn.execute(
            "INSERT INTO web_messages (session_id, question) VALUES (%s, %s) "
            "RETURNING id",
            (conversation_id, question),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO unanswered_messages (message_id, last_entry_id) "
            "SELECT %s, COALESCE(MAX(id), 0) FROM conversation_entries "
            "WHERE session_id = %s",
            (message_id, conversation_id),
        )
    return UnansweredMessage(message_id, conversation_id, question)


def unanswered_messages(db: Database) -> list[UnansweredMessage]:
    """The messages that still wait for a reply, the oldest first."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT id, session_id AS conversation_id, question, "
            "EXTRACT(EPOCH FROM now() - stored_at)::integer AS waited "
            "FROM unanswered_messages "
            "JOIN web_messages ON id = message_id ORDER BY id"
        ).fetchall()
    return [UnansweredMessage(**row) for row in rows]


def start_attempt(db: Database, message: UnansweredMessage) -> bool:
    """Get ready to answer the message, or stop waiting and tell that it is over.

    It is over after MAX_ATTEMPTS, and when the conversation has already
    ended: a customer who left an hour ago must not get their order changed
    now. The attempt is counted before it starts, because one that makes the
    server fall counts nothing afterwards.

    Each attempt answers the whole message from the start. What an earlier
    one left in the conversation is deleted, or Claude would read the
    question twice. The state goes too, because it may count what was
    deleted: without it, the returns policy is sent again.
    """
    with db.connection() as conn:
        waiting = conn.execute(
            "UPDATE unanswered_messages SET attempts = attempts + 1 "
            "WHERE message_id = %s AND attempts < %s AND message_id IN "
            "(SELECT id FROM web_messages "
            "WHERE stored_at >= now() - make_interval(mins => %s)) "
            "RETURNING last_entry_id",
            (message.id, MAX_ATTEMPTS, CONVERSATION_ENDS_AFTER_MINUTES),
        ).fetchone()
        if waiting is None:
            _stop_waiting(conn, message)
            return False
        deleted = conn.execute(
            "DELETE FROM conversation_entries WHERE session_id = %s AND id > %s",
            (message.conversation_id, waiting["last_entry_id"]),
        )
        if deleted.rowcount:
            conn.execute(
                "DELETE FROM conversation_states WHERE session_id = %s",
                (message.conversation_id,),
            )
    return True


def save_reply(db: Database, message: UnansweredMessage, reply: str) -> None:
    """Save the reply to the message, which waits no more."""
    with db.connection() as conn:
        conn.execute(
            "UPDATE web_messages SET reply = %s WHERE id = %s", (reply, message.id)
        )
        _stop_waiting(conn, message)


def give_up(db: Database, message: UnansweredMessage) -> None:
    """Leave the message without a reply. The page asks the customer to send it again."""
    with db.connection() as conn:
        _stop_waiting(conn, message)


def _stop_waiting(conn: Connection, message: UnansweredMessage) -> None:
    conn.execute("DELETE FROM unanswered_messages WHERE message_id = %s", (message.id,))