"""The questions Helpdeskly hands off to the shop's team, until a person answers."""

import sqlite3
from dataclasses import dataclass

from helpdeskly import storage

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
    conn: sqlite3.Connection,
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
    TooManyOpenHandoffs and saves nothing.
    """
    with conn:
        updated = conn.execute(
            "UPDATE handoffs SET reply_to = ?, summary = ? "
            "WHERE session_id = ? AND order_number IS ? AND answered_at IS NULL",
            (reply_to, summary, conversation, order_number),
        )
        if updated.rowcount == 0:
            conn.execute(
                "INSERT INTO handoffs (session_id, reply_to, order_number, summary) "
                "VALUES (?, ?, ?, ?)",
                (conversation, reply_to, order_number, summary),
            )
        [of_conversation, of_address] = conn.execute(
            "SELECT COUNT(*) FILTER (WHERE session_id = ?), "
            "COUNT(*) FILTER (WHERE LOWER(reply_to) = LOWER(?)) "
            "FROM handoffs WHERE answered_at IS NULL",
            (conversation, reply_to),
        ).fetchone()
        if (
            of_conversation > MAX_OPEN_PER_CONVERSATION
            or of_address > MAX_OPEN_PER_ADDRESS
        ):
            raise TooManyOpenHandoffs


def open_handoffs(conn: sqlite3.Connection) -> list[Handoff]:
    """The questions nobody has answered yet, the one that waits longest first."""
    rows = conn.execute(
        "SELECT * FROM handoffs WHERE answered_at IS NULL ORDER BY id"
    ).fetchall()
    return [_handoff_from_row(conn, row) for row in rows]


def _handoff_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Handoff:
    number = row["order_number"]
    return Handoff(
        id=row["id"],
        created_at=row["created_at"],
        reply_to=row["reply_to"],
        order_number=number,
        placed_with_reply_to=(
            None
            if number is None
            else storage.find_order(conn, number, row["reply_to"]) is not None
        ),
        summary=row["summary"],
        conversation=row["session_id"],
    )


def mark_answered(conn: sqlite3.Connection, handoff_id: int) -> bool:
    """Take a question off the list, and tell if it was there."""
    with conn:
        answered = conn.execute(
            "UPDATE handoffs SET answered_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND answered_at IS NULL",
            (handoff_id,),
        )
    return answered.rowcount == 1