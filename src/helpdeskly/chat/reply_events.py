"""How a reply goes, in the database, so that any copy of the page can show it."""

from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Json

from helpdeskly.chat.news import tell
from helpdeskly.chat.unanswered import UnansweredMessage, still_ours
from helpdeskly.db.storage import Database


@dataclass(frozen=True)
class Event:
    """Something the customer sees of a reply, such as a piece of its text."""

    name: str
    data: dict[str, Any]


@dataclass(frozen=True)
class Progress:
    """What is new in a reply, by the id of each event, and where its message is.

    ahead is how many others are before it in the line, or None when it is not
    waiting there. A message is usually taken at once, so it counts as waiting
    only when it has been in the line for a second.
    """

    events: dict[int, Event]
    ahead: int | None
    over: bool


def add_events(db: Database, message: UnansweredMessage, events: list[Event]) -> None:
    """Save what happened in a reply, unless another copy has the message now.

    It happens many times a second, so it does not wait for the disk as all the
    rest does. If the database fell and lost the last ones, the customer would
    still get the whole reply at the end.
    """
    with db.connection() as conn, conn.cursor() as cursor:
        conn.execute("SET LOCAL synchronous_commit TO off")
        if not still_ours(message, conn):
            return
        cursor.executemany(
            "INSERT INTO reply_events (message_id, event, data) VALUES (%s, %s, %s)",
            [(message.id, event.name, Json(event.data)) for event in events],
        )
        tell(conn, message.id)


def progress_of(db: Database, message_id: int, after: int = 0) -> Progress:
    """What happened in the reply to a message after the event with this id."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT id, event, data FROM reply_events "
            "WHERE message_id = %s AND id > %s ORDER BY id",
            (message_id, after),
        ).fetchall()
        place = conn.execute(
            "SELECT held_until IS NULL AND stored_at < now() - interval '1 second' "
            "AS waiting, (SELECT COUNT(*) FROM unanswered_messages "
            "WHERE held_until IS NULL AND message_id < %s) AS ahead "
            "FROM unanswered_messages JOIN web_messages ON id = message_id "
            "WHERE message_id = %s",
            (message_id, message_id),
        ).fetchone()
    return Progress(
        {row["id"]: Event(row["event"], row["data"]) for row in rows},
        place["ahead"] if place and place["waiting"] else None,
        place is None,
    )


def ask_to_confirm(db: Database, message: UnansweredMessage, change_id: str) -> bool:
    """Leave a question for the customer, which any copy of the page can answer.

    It tells whether it did: a copy that lost its message asks nothing.
    """
    with db.connection() as conn:
        ours = still_ours(message, conn)
        if ours:
            conn.execute(
                "INSERT INTO confirmations (id, message_id) VALUES (%s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (change_id, message.id),
            )
    return ours


def decide(db: Database, message_id: int, change_id: str, confirmed: bool) -> bool:
    """Save what the customer decided, and tell if a change waited for it."""
    with db.connection() as conn:
        decided = conn.execute(
            "UPDATE confirmations SET confirmed = %s "
            "WHERE id = %s AND message_id = %s AND confirmed IS NULL",
            (confirmed, change_id, message_id),
        )
        tell(conn, message_id)
    return decided.rowcount == 1


def is_decided(db: Database, change_id: str) -> bool:
    """Tell whether the customer decided, or nobody has to because of a new attempt."""
    with db.connection() as conn:
        waiting = conn.execute(
            "SELECT 1 FROM confirmations WHERE id = %s AND confirmed IS NULL",
            (change_id,),
        ).fetchone()
    return waiting is None


def end_question(db: Database, change_id: str) -> bool:
    """Wait no more for the customer, and tell if they confirmed the change.

    Without an answer it counts as a no, so one that comes later changes nothing.
    It can be asked again, and says the same.
    """
    with db.connection() as conn:
        row = conn.execute(
            "UPDATE confirmations SET confirmed = COALESCE(confirmed, FALSE) "
            "WHERE id = %s RETURNING confirmed",
            (change_id,),
        ).fetchone()
    return bool(row and row["confirmed"])