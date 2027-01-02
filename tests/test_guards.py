import asyncio
import logging
from functools import partial

import pytest
from fakes import all_at_once

from helpdeskly.agent.guards import (
    TooManyFailedLookups,
    count_failed_lookups,
    email_guard,
    find_customer_order,
    too_many_emails_message,
)
from helpdeskly.chat.conversations import add_email
from helpdeskly.cli import main
from helpdeskly.db import storage

LUCIA = "lucia.martin@example.com"
MARCO = "marco.rossi@example.com"

EMAILS = ["lucia@example.com", "lucia.m@example.com", "l.martin@example.com"]
DENIED = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": too_many_emails_message(),
    }
}


@pytest.fixture
def db():
    """The test shop's database, open for the whole test."""
    main(["seed"])
    with storage.open_database() as db:
        yield db


def lookup(guard, email, order_number=1042, conversation="conversation-1"):
    """What the guard decides about a call to find_order, as Claude Code asks it."""
    tool_input = {"order_number": order_number, "email": email}
    hook_input = {
        "hook_event_name": "PreToolUse",
        "session_id": conversation,
        "tool_name": "mcp__shop__find_order",
        "tool_input": tool_input,
    }
    return asyncio.run(guard(hook_input, "toolu_01A", {"signal": None}))


def test_the_guard_lets_the_first_three_emails_through(db):
    guard = email_guard(db)

    assert [lookup(guard, email) for email in EMAILS] == [{}, {}, {}]


def test_the_guard_denies_a_fourth_email_and_logs_it(db, caplog):
    guard = email_guard(db)
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, "lucia.martin@example.com") == DENIED
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "Denied mcp__shop__find_order: too many email addresses in one conversation"
    )


def test_the_guard_lets_through_an_email_already_used_in_any_letter_case(db):
    guard = email_guard(db)
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, " Lucia@Example.COM ", order_number=1043) == {}


def test_the_guard_leaves_an_input_without_an_email_to_the_tool_schema(db):
    guard = email_guard(db)
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, None) == {}


def test_each_conversation_has_its_own_count_of_emails(db):
    guard = email_guard(db)
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, LUCIA, conversation="conversation-2") == {}


def test_the_count_goes_on_when_the_conversation_does(db):
    for email in EMAILS:
        lookup(email_guard(db), email)

    assert lookup(email_guard(db), LUCIA) == DENIED


def fail_lookups(db, pairs):
    """Look up orders that do not match, checking that each one says so."""
    for number, email in pairs:
        assert find_customer_order(db, number, email) is None


def guesses(count):
    return [f"guess{number}@example.com" for number in range(count)]


@pytest.mark.parametrize("number", [1042, 9999])
def test_five_wrong_emails_block_an_order_number_that_exists_or_not(
    db, caplog, number
):
    fail_lookups(db, [(number, email) for email in guesses(5)])

    with pytest.raises(TooManyFailedLookups):
        find_customer_order(db, number, LUCIA)
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Too many failed lookups: order {number} not looked up"
    )


def test_an_email_tried_on_five_wrong_order_numbers_is_blocked(db):
    fail_lookups(db, [(number, LUCIA) for number in range(2001, 2006)])

    with pytest.raises(TooManyFailedLookups):
        find_customer_order(db, 1042, LUCIA)
    assert find_customer_order(db, 1044, MARCO).number == 1044


def test_the_same_mistake_counts_once_in_any_letter_case(db):
    fail_lookups(db, [(1042, MARCO), (1042, " Marco.Rossi@Example.COM ")] * 5)

    assert find_customer_order(db, 1042, LUCIA).number == 1042


def test_a_blocked_order_can_be_looked_up_again_after_a_day(db):
    fail_lookups(db, [(1042, email) for email in guesses(5)])
    with db.connection() as conn:
        conn.execute("UPDATE failed_lookups SET failed_at = now() - interval '1 day'")

    assert find_customer_order(db, 1042, LUCIA).number == 1042
    assert count_failed_lookups(conn, 1042, LUCIA) == (0, 0)


def test_emails_that_arrive_at_once_do_not_get_past_the_limit(crowd):
    allowed = all_at_once(
        [partial(add_email, crowd, "one", email, limit=3) for email in guesses(20)]
    )

    assert sorted(allowed) == [False] * 17 + [True] * 3


def test_guesses_that_arrive_at_once_do_not_get_past_the_limit(crowd):
    def guess(email):
        try:
            return find_customer_order(crowd, 1042, email)
        except TooManyFailedLookups:
            return "blocked"

    answers = all_at_once([partial(guess, email) for email in guesses(20)])

    assert (answers.count(None), answers.count("blocked")) == (5, 15)