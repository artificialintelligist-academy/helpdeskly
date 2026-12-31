"""The line of messages that wait for a reply, which every copy of the page shares."""

from collections.abc import Iterable
from dataclasses import dataclass

from psycopg.errors import UniqueViolation

from helpdeskly.conversations import CONVERSATION_ENDS_AFTER_MINUTES
from helpdeskly.storage import Connection, Database

# A message that makes the server fall must not make it fall for ever.
MAX_ATTEMPTS = 3
# A copy of the page that falls says nothing, so its messages are free again
# when it has not renewed them for this long.
HOLD_SECONDS = 15


class StillAnswering(Exception):
    """The conversation already has a message without a reply."""


@dataclass(frozen=True)
class UnansweredMessage:
    """A message of a customer that this copy of the page has to answer.

    attempt says how many times someone has started to answer it, this one
    included. It is also what proves that this copy still has the message:
    when another one takes it, the number goes up. waited is how many
    seconds ago the customer sent it.
    """

    id: int
    conversation_id: str
    question: str
    attempt: int
    waited: float

    @property
    def is_over(self) -> bool:
        """Tell whether nobody must answer it any more.

        That is after MAX_ATTEMPTS, and when the conversation has already
        ended: a customer who left an hour ago must not get their order
        changed now.
        """
        return (
            self.attempt > MAX_ATTEMPTS
            or self.waited > CONVERSATION_ENDS_AFTER_MINUTES * 60
        )


def add_message(db: Database, conversation_id: str, question: str) -> None:
    """Save what the customer wrote, and put it in the line.

    Both are saved together, so no message can be taken and then forgotten.
    The last piece of the conversation so far is saved too, to know later
    which ones an unfinished reply added. The database takes one message of a
    conversation at a time, so for another one it raises StillAnswering, also
    when two copies of the page get them at the same instant.
    """
    try:
        with db.connection() as conn:
            message_id = conn.execute(
                "INSERT INTO web_messages (session_id, question) VALUES (%s, %s) "
                "RETURNING id",
                (conversation_id, question),
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO unanswered_messages "
                "(message_id, session_id, last_entry_id) "
                "SELECT %s, %s, COALESCE(MAX(id), 0) FROM conversation_entries "
                "WHERE session_id = %s",
                (message_id, conversation_id, conversation_id),
            )
    except UniqueViolation as error:
        raise StillAnswering from error


def unanswered_message(db: Database, conversation_id: str) -> int | None:
    """The id of the message of a conversation that has no reply yet."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT message_id FROM unanswered_messages WHERE session_id = %s",
            (conversation_id,),
        ).fetchone()
    return row and row["message_id"]


@dataclass(frozen=True)
class Place:
    """Where a message is: waiting in the line, with others before it, or not."""

    waiting: bool
    ahead: int


def place_of(db: Database, message_id: int) -> Place | None:
    """Where a message without a reply is, or None when it is over.

    A message is usually taken at once, so it counts as waiting only when it
    has been in the line for a second.
    """
    with db.connection() as conn:
        row = conn.execute(
            "SELECT held_until IS NULL AND stored_at < now() - interval '1 second' "
            "AS waiting, (SELECT COUNT(*) FROM unanswered_messages "
            "WHERE held_until IS NULL AND message_id < %s) AS ahead "
            "FROM unanswered_messages JOIN web_messages ON id = message_id "
            "WHERE message_id = %s",
            (message_id, message_id),
        ).fetchone()
    return row and Place(**row)


def count_waiting(db: Database) -> int:
    """How many messages are in the line and nobody answers yet."""
    with db.connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS waiting FROM unanswered_messages "
            "WHERE held_until IS NULL"
        ).fetchone()["waiting"]


def take_message(db: Database, fallen_too: bool = True) -> UnansweredMessage | None:
    """Take the oldest message that nobody is answering, for HOLD_SECONDS.

    SKIP LOCKED makes each copy pass over the message that another one is
    taking at that instant, so no two get the same and nobody waits. With
    fallen_too, a message whose time is up is free too, because its copy fell.

    Each attempt answers the whole message from the start. What an earlier
    one left in the conversation is deleted, or Claude would read the
    question twice. The state goes too, because it may count what was
    deleted: without it, the returns policy is sent again.
    """
    with db.connection() as conn:
        taken = conn.execute(
            "UPDATE unanswered_messages SET attempts = attempts + 1, "
            "held_until = now() + make_interval(secs => %s) "
            "FROM web_messages WHERE id = message_id AND message_id = ("
            "SELECT message_id FROM unanswered_messages "
            "WHERE held_until IS NULL OR (held_until < now() AND %s) "
            "ORDER BY message_id LIMIT 1 FOR UPDATE SKIP LOCKED) "
            "RETURNING message_id, web_messages.session_id, question, attempts, "
            "last_entry_id, "
            "EXTRACT(EPOCH FROM now() - stored_at)::double precision AS waited",
            (HOLD_SECONDS, fallen_too),
        ).fetchone()
        if taken is None:
            return None
        message = UnansweredMessage(
            taken["message_id"],
            taken["session_id"],
            taken["question"],
            taken["attempts"],
            taken["waited"],
        )
        deleted = conn.execute(
            "DELETE FROM conversation_entries WHERE session_id = %s AND id > %s",
            (message.conversation_id, taken["last_entry_id"]),
        )
        if deleted.rowcount:
            conn.execute(
                "DELETE FROM conversation_states WHERE session_id = %s",
                (message.conversation_id,),
            )
    return message


def keep(
    db: Database, messages: Iterable[UnansweredMessage]
) -> list[UnansweredMessage]:
    """Have the messages for HOLD_SECONDS more, and return the ones we still have.

    The others were taken again, because nobody had renewed them in time, or
    they are over or back in the line.
    """
    held = list(messages)
    with db.connection() as conn:
        rows = conn.execute(
            "UPDATE unanswered_messages "
            "SET held_until = now() + make_interval(secs => %s) "
            "WHERE held_until IS NOT NULL AND (message_id, attempts) IN "
            "(SELECT * FROM unnest(%s::bigint[], %s::integer[])) "
            "RETURNING message_id, attempts",
            (HOLD_SECONDS, [m.id for m in held], [m.attempt for m in held]),
        ).fetchall()
    kept = {(row["message_id"], row["attempts"]) for row in rows}
    return [message for message in held if (message.id, message.attempt) in kept]


def still_ours(message: UnansweredMessage, conn: Connection) -> bool:
    """Tell whether this copy has the message, and keep it so until conn is done."""
    row = conn.execute(
        "SELECT 1 FROM unanswered_messages WHERE message_id = %s AND attempts = %s "
        "FOR SHARE",
        (message.id, message.attempt),
    ).fetchone()
    return row is not None


def let_go(db: Database, message: UnansweredMessage) -> None:
    """Put the message back in the line, for whichever copy is free."""
    with db.connection() as conn:
        conn.execute(
            "UPDATE unanswered_messages SET held_until = NULL "
            "WHERE message_id = %s AND attempts = %s",
            (message.id, message.attempt),
        )


def save_reply(db: Database, message: UnansweredMessage, reply: str) -> bool:
    """Save the reply to the message, which waits no more, and tell if it was ours.

    If another copy took the message, that one saves its own reply.
    """
    with db.connection() as conn:
        ours = _leave_the_line(conn, message)
        if ours:
            conn.execute(
                "UPDATE web_messages SET reply = %s WHERE id = %s", (reply, message.id)
            )
    return ours


def give_up(db: Database, message: UnansweredMessage) -> bool:
    """Leave the message without a reply, and tell if it was ours.

    The page asks the customer to send it again.
    """
    with db.connection() as conn:
        return _leave_the_line(conn, message)


def _leave_the_line(conn: Connection, message: UnansweredMessage) -> bool:
    left = conn.execute(
        "DELETE FROM unanswered_messages WHERE message_id = %s AND attempts = %s",
        (message.id, message.attempt),
    )
    return left.rowcount == 1