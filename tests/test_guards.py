import asyncio
import logging

from helpdeskly.guards import email_guard, too_many_emails_message

EMAILS = ["lucia@example.com", "lucia.m@example.com", "l.martin@example.com"]
DENIED = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": too_many_emails_message(),
    }
}


def lookup(guard, email, order_number=1042):
    """What the guard decides about a call to find_order, as Claude Code asks it."""
    tool_input = {"order_number": order_number, "email": email}
    hook_input = {
        "hook_event_name": "PreToolUse",
        "tool_name": "mcp__shop__find_order",
        "tool_input": tool_input,
    }
    return asyncio.run(guard(hook_input, "toolu_01A", {"signal": None}))


def test_the_guard_lets_the_first_three_emails_through():
    guard = email_guard()

    assert [lookup(guard, email) for email in EMAILS] == [{}, {}, {}]


def test_the_guard_denies_a_fourth_email_and_logs_it(caplog):
    guard = email_guard()
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, "lucia.martin@example.com") == DENIED
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "Denied mcp__shop__find_order: too many email addresses in one conversation"
    )


def test_the_guard_lets_through_an_email_already_used_in_any_letter_case():
    guard = email_guard()
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, " Lucia@Example.COM ", order_number=1043) == {}


def test_the_guard_leaves_an_input_without_an_email_to_the_tool_schema():
    guard = email_guard()
    for email in EMAILS:
        lookup(guard, email)

    assert lookup(guard, None) == {}


def test_each_conversation_has_its_own_count_of_emails():
    first, second = email_guard(), email_guard()
    for email in EMAILS:
        lookup(first, email)

    assert lookup(second, "lucia.martin@example.com") == {}