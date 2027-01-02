"""What the shop knows of the cost and the wait of each reply, and how it says it."""

from decimal import Decimal

import pytest

from helpdeskly.chat.conversations import forget_old_conversations
from helpdeskly.chat.unanswered import add_message, save_reply, take_message
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.observability.measures import Stopwatch, report, save_measures

START = {"type": "message_start"}
TEXT = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}}


@pytest.fixture
def db():
    with storage.open_database() as db:
        yield db


@pytest.fixture
def clock(monkeypatch):
    """A clock that the test moves by hand."""

    class Clock:
        now = 100.0

        def perf_counter(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr("helpdeskly.observability.measures.time", clock)
    return clock


class Times:
    """A stopwatch that has already stopped."""

    def __init__(self, first_text, total):
        self.to_first_text = first_text
        self._total = total

    def total(self):
        return self._total


def measured(db, conversation, dollars, first_text, total, reply="Hello."):
    """Save a message that was answered, or that failed when there is no reply."""
    add_message(db, conversation, "Where is my order?")
    message = take_message(db)
    if reply:
        save_reply(db, message, reply)

    save_measures(db, message.id, Decimal(dollars), Times(first_text, total), True)


def test_the_wait_ends_with_the_first_text_of_the_reply_itself(clock):
    stopwatch = Stopwatch()
    for second, event in [(1, START), (2, TEXT), (4, START), (5, TEXT), (6, TEXT)]:
        clock.now = 100 + second
        stopwatch.watch(event)
    clock.now = 107

    # The text of second 2 came before a tool, so it was not the reply.
    assert stopwatch.to_first_text == 5
    assert stopwatch.total() == 7


def test_the_time_a_customer_takes_to_decide_is_not_a_wait(clock):
    stopwatch = Stopwatch()
    stopwatch.leave_out(40)
    clock.now = 143
    stopwatch.watch(START)
    stopwatch.watch(TEXT)

    assert stopwatch.to_first_text == 3


def test_the_time_in_the_line_counts_as_waiting(db):
    add_message(db, "one", "Where is my order?")
    with db.connection() as conn:
        conn.execute(
            "UPDATE web_messages SET stored_at = now() - interval '90 seconds'"
        )

    message = take_message(db)

    assert 90 <= message.waited < 100
    assert Stopwatch(message.waited).total() >= 90


def test_costs_says_what_is_normal_and_which_ones_are_the_worst(db, capsys):
    measured(db, "one", "0.0100", 2.0, 3.0)
    measured(db, "one", "0.0050", 1.0, 2.0)
    measured(db, "two", "0.0400", 9.0, 12.0)
    measured(db, "three", "0.0200", 3.0, 4.0)
    measured(db, "four", "0.0010", None, 36.0, reply=None)

    assert main(["costs"]) == 0
    assert capsys.readouterr().out == (
        "Conversations of the last 30 days: 4, $0.0760 in total\n"
        "Cost of a conversation: $0.0175, and 1 in 10 is over $0.0340\n"
        "First text of a reply: 2.5 s, and 1 in 10 is over 7.2 s\n"
        "Whole reply: 3.5 s, and 1 in 10 is over 9.6 s\n"
        "\n"
        "The most expensive conversations:\n"
        "  $0.0400, messages: 1, two\n"
        "  $0.0200, messages: 1, three\n"
        "  $0.0150, messages: 2, one\n"
        "\n"
        "The slowest replies:\n"
        "  first text 9.0 s, whole 12.0 s, two\n"
        "  first text 3.0 s, whole 4.0 s, three\n"
        "  first text 2.0 s, whole 3.0 s, one\n"
    )


@pytest.mark.parametrize("late_first", [True, False])
def test_a_copy_that_did_not_end_the_reply_only_adds_its_cost(db, capsys, late_first):
    add_message(db, "one", "Where is my order?")
    message = take_message(db)
    save_reply(db, message, "Hello.")
    late, good = (Times(9.0, 12.0), False), (Times(2.0, 3.0), True)
    for times, ended in [late, good] if late_first else [good, late]:
        save_measures(db, message.id, Decimal("0.0100"), times, ended)

    main(["costs"])

    output = capsys.readouterr().out
    assert "  $0.0200, messages: 1, one\n" in output
    assert "  first text 2.0 s, whole 3.0 s, one\n" in output


def test_costs_can_look_at_the_last_hours_only(db, capsys):
    measured(db, "one", "0.0400", 9.0, 12.0)
    with db.connection() as conn:
        conn.execute("UPDATE web_messages SET stored_at = now() - interval '2 hours'")
    measured(db, "one", "0.0100", 2.0, 3.0)

    assert main(["costs", "--hours", "1"]) == 0
    assert capsys.readouterr().out == (
        "Conversations of the last hour: 1, $0.0100 in total\n"
        "Cost of a conversation: $0.0100, and 1 in 10 is over $0.0100\n"
        "First text of a reply: 2.0 s, and 1 in 10 is over 2.0 s\n"
        "Whole reply: 3.0 s, and 1 in 10 is over 3.0 s\n"
        "\n"
        "The most expensive conversations:\n"
        "  $0.0100, messages: 1, one\n"
        "\n"
        "The slowest replies:\n"
        "  first text 2.0 s, whole 3.0 s, one\n"
    )


def test_conversations_that_cost_nothing_do_not_hide_the_normal_cost(db, capsys):
    measured(db, "one", "0.0200", 2.0, 3.0)
    for name in ("two", "three"):
        measured(db, name, "0", None, 36.0, reply=None)

    assert main(["costs"]) == 0
    output = capsys.readouterr().out
    assert "last 30 days: 3, $0.0200 in total" in output
    assert "Cost of a conversation: $0.0200, and 1 in 10 is over $0.0200" in output


def test_costs_before_any_conversation(capsys):
    assert main(["costs"]) == 0
    assert capsys.readouterr().out == (
        "Conversations of the last 30 days: 0, $0.0000 in total\n"
    )


def test_the_measures_are_forgotten_with_the_conversation(db):
    measured(db, "one", "0.0100", 2.0, 3.0)
    with db.connection() as conn:
        conn.execute("UPDATE web_messages SET stored_at = now() - interval '31 days'")

    forget_old_conversations(db)

    with db.connection() as conn:
        assert conn.execute("SELECT * FROM reply_measures").fetchall() == []
    assert report(db, 24 * 365).conversations == []