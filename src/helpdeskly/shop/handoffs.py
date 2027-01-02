"""The questions Helpdeskly hands off to the shop's team, until a person answers."""

from dataclasses import dataclass
from datetime import UTC

from psycopg.rows import DictRow

from helpdeskly.db.storage import Connection, Database, Lock, one_at_a_time
from helpdeskly.shop.orders import find_order

# One customer rarely has more questions open than these. Without a limit,
# someone could bury the team's list under made-up ones. The address counts
# across conversations, because starting another conversation is free.
MAX_OPEN_PER_CONVERSATION = 3
MAX_OPEN_PER_ADDRESS = 5


class TooManyOpenHandoffs(Exception):
    """The team already has too many open questions of this customer."""


@dataclass(frozen=True)
class Handoff:
    """A question of a customer that a person of the team must answer by email.

    The summary is what Claude wrote for the team. The order number and the
    email address are what the customer said, so placed_with_reply_to tells
    whether that order was placed with that address. It is None without an
    order number. conversation is the id of the conversation it comes from.
    """

    id: int
    created_at: str
    reply_to: str
    order_number: int | None
    placed_with_reply_to: bool | None
    summary: str
    conversation: str


def hand_off(
    db: Database,
    conversation: str,
    reply_to: str,
    order_number: int | None,
    summary: str,
) -> None:
    """Leave a question for the team, or bring up to date the one already there.

    A customer may add something to a question nobody has answered yet. The
    team must not get it twice, so a conversation has one open handoff for
    each order, and one for everything that is about no order. When it would
    leave more than MAX_OPEN_PER_CONVERSATION open in the conversation, or
    more than MAX_OPEN_PER_ADDRESS with the address, it raises
    TooManyOpenHandoffs and saves nothing. It takes one question at a time, so
    two of them cannot both use the last place.
    """
    with db.connection() as conn:
        one_at_a_time(conn, Lock.HANDOFFS)
        updated = conn.execute(
            "UPDATE handoffs SET reply_to = %s, summary = %s "
            "WHERE session_id = %s AND order_number IS NOT DISTINCT FROM %s "
            "AND answered_at IS NULL",
            (reply_to, summary, conversation, order_number),
        )
        if updated.rowcount == 0:
            conn.execute(
                "INSERT INTO handoffs (session_id, reply_to, order_number, summary) "
                "VALUES (%s, %s, %s, %s)",
                (conversation, reply_to, order_number, summary),
            )
        waiting = conn.execute(
            "SELECT COUNT(*) FILTER (WHERE session_id = %s) AS of_conversation, "
            "COUNT(*) FILTER (WHERE LOWER(reply_to) = LOWER(%s)) AS of_address "
            "FROM handoffs WHERE answered_at IS NULL",
            (conversation, reply_to),
        ).fetchone()
        if (
            waiting["of_conversation"] > MAX_OPEN_PER_CONVERSATION
            or waiting["of_address"] > MAX_OPEN_PER_ADDRESS
        ):
            raise TooManyOpenHandoffs


def open_handoffs(db: Database) -> list[Handoff]:
    """The questions nobody has answered yet, the one that waits longest first."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM handoffs WHERE answered_at IS NULL ORDER BY id"
        ).fetchall()
        return [_handoff_from_row(conn, row) for row in rows]


def _handoff_from_row(conn: Connection, row: DictRow) -> Handoff:
    number = row["order_number"]
    return Handoff(
        id=row["id"],
        created_at=f"{row['created_at'].astimezone(UTC):%Y-%m-%d %H:%M:%S}",
        reply_to=row["reply_to"],
        order_number=number,
        placed_with_reply_to=(
            None
            if number is None
            else find_order(conn, number, row["reply_to"]) is not None
        ),
        summary=row["summary"],
        conversation=row["session_id"],
    )


def mark_answered(db: Database, handoff_id: int) -> bool:
    """Take a question off the list, and tell if it was there."""
    with db.connection() as conn:
        answered = conn.execute(
            "UPDATE handoffs SET answered_at = now() "
            "WHERE id = %s AND answered_at IS NULL",
            (handoff_id,),
        )
    return answered.rowcount == 1