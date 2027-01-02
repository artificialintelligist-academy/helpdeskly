"""What each reply of the chat page cost and how long the customer waited for it."""

import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import median, quantiles
from typing import Any

from helpdeskly.db.storage import Database

MICRODOLLARS = 1_000_000
# How many conversations and replies the report names, the worst ones.
WORST = 3


class Stopwatch:
    """Time a reply as the customer lives it, from the moment they send the message.

    A stream of events tells little until the first text of the reply shows
    up, and that is when the wait feels over. What Claude writes before it
    uses a tool does not count, because it is not the reply.
    """

    def __init__(self, waited: float = 0) -> None:
        """Start to count, with the seconds the customer had already waited."""
        self._started = time.perf_counter() - waited
        self._first_text: float | None = None

    def watch(self, event: dict[str, Any]) -> None:
        """Take each event of the API's stream, to notice the first text."""
        if event["type"] == "message_start":
            self._first_text = None
        elif (
            event["type"] == "content_block_delta"
            and event["delta"]["type"] == "text_delta"
            and self._first_text is None
        ):
            self._first_text = time.perf_counter()

    def leave_out(self, seconds: float) -> None:
        """Do not count this time, which the customer took to decide something."""
        self._started += seconds

    @property
    def to_first_text(self) -> float | None:
        """Seconds until the first text of the reply, or None when there is none."""
        return None if self._first_text is None else self._first_text - self._started

    def total(self) -> float:
        """Seconds until now."""
        return time.perf_counter() - self._started


def save_measures(
    db: Database, message_id: int, cost: Decimal, stopwatch: Stopwatch, ended: bool
) -> None:
    """Save what the reply to a message cost and how long it took.

    A message that got no reply is saved too, because it also cost money. The
    cost is kept as a whole number of millionths of a dollar, so adding up
    many of them loses nothing. A copy of the page that did not end the reply,
    because another one did or will, only adds its cost: the times are the ones
    of the reply that the customer got.
    """
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO reply_measures "
            "(message_id, microdollars, first_text_seconds, seconds) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (message_id) DO UPDATE SET "
            "microdollars = reply_measures.microdollars + excluded.microdollars, "
            "first_text_seconds = CASE WHEN %s THEN excluded.first_text_seconds "
            "ELSE reply_measures.first_text_seconds END, "
            "seconds = CASE WHEN %s THEN excluded.seconds "
            "ELSE reply_measures.seconds END",
            (
                message_id,
                round(cost * MICRODOLLARS),
                stopwatch.to_first_text,
                stopwatch.total(),
                ended,
                ended,
            ),
        )


@dataclass(frozen=True)
class Spread:
    """What is normal in a set of numbers, and what the worst ones look like.

    Half of the numbers are typical or less, and 1 in 10 is high or more. An
    average would hide the few customers who wait a lot behind the many who
    do not.
    """

    typical: float
    high: float


def spread_of(numbers: Sequence[float]) -> Spread:
    """The spread of one number or more."""
    return Spread(median(numbers), quantiles(numbers, n=10, method="inclusive")[-1])


@dataclass(frozen=True)
class ConversationCost:
    """What all the replies of a conversation cost."""

    conversation: str
    messages: int
    cost: Decimal


@dataclass(frozen=True)
class ReplyWait:
    """How long a customer waited for a reply."""

    conversation: str
    first_text: float
    total: float


@dataclass(frozen=True)
class Report:
    """The cost of each conversation and the wait of each reply, the worst first."""

    conversations: list[ConversationCost]
    replies: list[ReplyWait]

    @property
    def cost(self) -> Decimal:
        return sum((each.cost for each in self.conversations), Decimal(0))


def report(db: Database, hours: int) -> Report:
    """Put together what is known of the messages of the last hours."""
    with db.connection() as conn:
        conversations = conn.execute(
            "SELECT session_id, COUNT(*) AS messages, "
            "SUM(microdollars)::bigint AS microdollars "
            "FROM reply_measures JOIN web_messages ON id = message_id "
            "WHERE stored_at >= now() - make_interval(hours => %s) "
            "GROUP BY session_id ORDER BY SUM(microdollars) DESC, session_id",
            (hours,),
        ).fetchall()
        replies = conn.execute(
            "SELECT session_id, first_text_seconds, seconds "
            "FROM reply_measures JOIN web_messages ON id = message_id "
            "WHERE reply IS NOT NULL AND first_text_seconds IS NOT NULL "
            "AND stored_at >= now() - make_interval(hours => %s) "
            "ORDER BY first_text_seconds DESC, id",
            (hours,),
        ).fetchall()
    return Report(
        [
            ConversationCost(
                row["session_id"],
                row["messages"],
                Decimal(row["microdollars"]) / MICRODOLLARS,
            )
            for row in conversations
        ],
        [
            ReplyWait(row["session_id"], row["first_text_seconds"], row["seconds"])
            for row in replies
        ],
    )