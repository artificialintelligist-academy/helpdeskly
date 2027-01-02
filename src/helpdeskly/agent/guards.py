"""Rules that hold for every tool call Claude makes, whatever the prompt says."""

import logging

from claude_agent_sdk import HookCallback, HookContext, HookInput, HookJSONOutput

from helpdeskly.chat.conversations import add_email
from helpdeskly.db.storage import Connection, Database, Lock, one_at_a_time
from helpdeskly.shop.orders import Order, find_order, normalize_email

# A customer may mistype their email and then write it again: a few addresses
# in one conversation are normal, a list of them is someone guessing.
MAX_EMAILS_PER_CONVERSATION = 3
# The same across conversations: this many different mistakes about one order,
# or with one email, are someone guessing.
MAX_FAILED_LOOKUPS = 5
FAILED_LOOKUPS_HOURS = 24

logger = logging.getLogger(__name__)


class TooManyFailedLookups(Exception):
    """Someone may be guessing, so the shop does not look the order up."""


def too_many_failed_lookups_message() -> str:
    """Tell Claude why the shop looked nothing up, and what to do next.

    It is the same whether the order exists or not and whether the email is
    the right one or not, so it gives nothing away.
    """
    return (
        "There have been too many failed lookups with this order number or this "
        "email address, so the shop did not look the order up. This does not "
        "say whether the order exists or the email is right. Do not ask the "
        "customer for another order number or email address: call "
        "hand_off_to_team, and then tell them that a person from the team will "
        "check and reply by email."
    )


def forget_failed_lookups(conn: Connection, hours: int) -> None:
    """Delete the failed lookups older than this many hours."""
    conn.execute(
        "DELETE FROM failed_lookups "
        "WHERE failed_at <= now() - make_interval(hours => %s)",
        (hours,),
    )


def add_failed_lookup(conn: Connection, number: int, email: str) -> None:
    """Remember that no order matched this number and email, once for each pair."""
    conn.execute(
        "INSERT INTO failed_lookups (order_number, email) VALUES (%s, %s) "
        "ON CONFLICT DO NOTHING",
        (number, normalize_email(email)),
    )


def count_failed_lookups(conn: Connection, number: int, email: str) -> tuple[int, int]:
    """Count the failed lookups of this order number, and those of this email."""
    row = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM failed_lookups WHERE order_number = %s) AS of_number, "
        "(SELECT COUNT(*) FROM failed_lookups WHERE email = %s) AS of_email",
        (number, normalize_email(email)),
    ).fetchone()
    return row["of_number"], row["of_email"]


def find_customer_order(db: Database, number: int, email: str) -> Order | None:
    """Look up an order for a customer, unless too many lookups have failed.

    The email is what proves that an order belongs to the customer, and
    someone could guess it one conversation at a time, or try one email on
    every order number. So each pair of number and email that matches no
    order is kept in the database, once, for FAILED_LOOKUPS_HOURS. When an
    order number or an email has MAX_FAILED_LOOKUPS of them, this raises
    TooManyFailedLookups, also for the right pair: otherwise the guesses
    could go on until one worked. Numbers that do not exist count too, so
    the limit does not tell which orders are real.

    Everything happens in one transaction, one conversation at a time, so two
    of them cannot both use the last attempt.
    """
    with db.connection() as conn:
        one_at_a_time(conn, Lock.FAILED_LOOKUPS)
        forget_failed_lookups(conn, FAILED_LOOKUPS_HOURS)
        if max(count_failed_lookups(conn, number, email)) >= MAX_FAILED_LOOKUPS:
            logger.warning("Too many failed lookups: order %s not looked up", number)
            raise TooManyFailedLookups
        order = find_order(conn, number, email)
        if order is None:
            add_failed_lookup(conn, number, email)
    return order


def too_many_emails_message() -> str:
    """Tell Claude why the shop stopped the call, and what to do next."""
    return (
        f"This conversation has already used {MAX_EMAILS_PER_CONVERSATION} "
        "different email addresses, so the shop looks up no order with "
        "another one. Do not ask the customer for more email addresses to look "
        "the order up: call hand_off_to_team, and then tell them that a person "
        "from the team will check and reply by email."
    )


def email_guard(db: Database) -> HookCallback:
    """Stop the shop's tools once a conversation tries too many email addresses.

    Every tool that opens an order needs the email address used to place it,
    so the email is what proves that an order belongs to the customer. Someone who
    knows an order number could ask Claude to try a list of addresses until
    one matches. The prompt tells Claude never to guess, but only this check
    makes sure: before each call it counts the different addresses the
    conversation has used, in any letter case, and denies a new one past
    MAX_EMAILS_PER_CONVERSATION. It runs before the call, not after the
    result, because Claude can ask for several calls at once and all of them
    are checked before any of them runs. An input with no email address is
    left to the tool's schema, which rejects it. The address to reply to in a
    handoff has another name, because it opens nothing. The count is in the
    database, by the id of the conversation, so it goes on when the
    conversation does, in another process or another day.
    """

    async def pre_tool_use(
        input_data: HookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        email = input_data.get("tool_input", {}).get("email")
        if not isinstance(email, str):
            return {}
        if add_email(
            db,
            input_data["session_id"],
            normalize_email(email),
            MAX_EMAILS_PER_CONVERSATION,
        ):
            return {}
        logger.warning(
            "Denied %s: too many email addresses in one conversation",
            input_data.get("tool_name"),
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": too_many_emails_message(),
            }
        }

    return pre_tool_use