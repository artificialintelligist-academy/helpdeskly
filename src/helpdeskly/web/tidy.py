"""What the chat page does on its own every hour: file tickets and forget old chats."""

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import anthropic
import psycopg
from anthropic.lib.credentials import WorkloadIdentityError

from helpdeskly.agent.client import explain_api_error
from helpdeskly.agent.ticket_writer import (
    TicketNotFiled,
    Turn,
    questions_and_replies,
    write_ticket,
)
from helpdeskly.chat.conversations import (
    CONVERSATION_ENDS_AFTER_MINUTES,
    forget_old_conversations,
)
from helpdeskly.db import storage
from helpdeskly.db.storage import Database, Lock
from helpdeskly.observability.pricing import metered
from helpdeskly.shop.tickets import Ticket, insert_ticket
from helpdeskly.web.metrics import Metrics, count_cost

# The page can run for months, so it files tickets and looks for old
# conversations all along.
TIDY_EVERY_SECONDS = 60 * 60

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EndedConversation:
    """What a customer said on the page and got answered since their last ticket."""

    id: str
    last_message_id: int
    turns: list[Turn]


def ended_conversations(db: Database) -> list[EndedConversation]:
    """The conversations that ended and still have messages without a ticket.

    A customer who comes back after a ticket was filed gets another one, with
    the new messages only, as in a chat that goes on another day.
    """
    with db.connection() as conn:
        ended = conn.execute(
            "SELECT session_id, MAX(id) AS last_message_id, "
            "COALESCE(last_message_id, 0) AS in_a_ticket "
            "FROM web_messages LEFT JOIN web_tickets USING (session_id) "
            "WHERE id > COALESCE(last_message_id, 0) "
            "GROUP BY session_id, in_a_ticket "
            "HAVING MAX(stored_at) < now() - make_interval(mins => %s) "
            "ORDER BY last_message_id",
            (CONVERSATION_ENDS_AFTER_MINUTES,),
        ).fetchall()
        return [
            EndedConversation(
                row["session_id"],
                row["last_message_id"],
                [
                    Turn(message["question"], message["reply"])
                    for message in conn.execute(
                        "SELECT question, reply FROM web_messages "
                        "WHERE session_id = %s AND id > %s AND id <= %s "
                        "AND reply IS NOT NULL ORDER BY id",
                        (
                            row["session_id"],
                            row["in_a_ticket"],
                            row["last_message_id"],
                        ),
                    )
                ],
            )
            for row in ended
        ]


def close_conversation(
    db: Database, ended: EndedConversation, ticket: Ticket | None
) -> None:
    """Save the ticket, if there is one, and ask Claude for no other."""
    with db.connection() as conn:
        if ticket is not None:
            insert_ticket(conn, *questions_and_replies(ended.turns), ticket)
        conn.execute(
            "INSERT INTO web_tickets (session_id, last_message_id) "
            "VALUES (%s, %s) ON CONFLICT (session_id) DO UPDATE SET "
            "last_message_id = excluded.last_message_id",
            (ended.id, ended.last_message_id),
        )


async def file_tickets(
    db: Database, client: anthropic.Anthropic, metrics: Metrics
) -> None:
    """File the ticket of each conversation that ended, and count what it cost.

    The ticket only counts what customers ask about: what a person must
    answer was handed off during the conversation. When the API fails, the
    conversation is tried again next time. When Claude's answer is not a
    ticket, or it cannot be saved, there is none, or the same conversation
    could be paid for again every hour. Whatever happens to one, the others
    get their ticket all the same, except when the database is away: then no
    other is paid for, and all of them are tried again next time. The request
    runs in a thread of its own, so the customers do not wait for it.
    """
    for ended in ended_conversations(db):
        try:
            ticket = None
            if ended.turns:
                with metered() as bill:
                    try:
                        ticket = await asyncio.to_thread(
                            write_ticket, client, ended.turns
                        )
                    finally:
                        count_cost(metrics, bill)
            close_conversation(db, ended, ticket)
        except (
            anthropic.APIStatusError,
            anthropic.APIConnectionError,
            WorkloadIdentityError,
        ) as error:
            logger.error(
                "No ticket filed, it will be tried again. %s", explain_api_error(error)
            )
        except TicketNotFiled as error:
            logger.error("No ticket filed. %s", error)
            close_conversation(db, ended, None)
        except storage.AWAY:
            raise
        except Exception:
            logger.exception("No ticket filed")
            close_conversation(db, ended, None)


async def keep_tidy(
    db: Database, client: anthropic.Anthropic, metrics: Metrics
) -> None:
    """File tickets and delete old conversations, now and every TIDY_EVERY_SECONDS."""
    while True:
        try:
            with only_one(Lock.TIDY) as free:
                if free:
                    try:
                        await file_tickets(db, client, metrics)
                    except Exception:
                        logger.exception("The tickets were not filed")
                    forget_old_conversations(db)
        except Exception:
            logger.exception("The page was not tidied")
        await asyncio.sleep(TIDY_EVERY_SECONDS)


@contextmanager
def only_one(lock: Lock) -> Iterator[bool]:
    """Tell whether no other copy of the page has the lock, and hold it if so.

    Two copies that file tickets at the same time would pay twice for each. It
    takes minutes, too long for a transaction, so the lock belongs to a
    connection that does nothing else. PostgreSQL frees it when the server
    ends, however it ends. When the computer of the server is gone without a
    word, PostgreSQL finds out in a minute, and not in the 2 hours it would
    take by default.
    """
    with psycopg.connect(
        storage.database_url(),
        autocommit=True,
        connect_timeout=storage.TIMEOUT_SECONDS,
        options="-c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 "
        "-c tcp_keepalives_count=3",
    ) as conn:
        [free] = conn.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()
        yield free