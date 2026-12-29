"""The metrics of the chat page: what they count, and that the alerts use them."""

import re
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest

from helpdeskly import storage
from helpdeskly.handoffs import hand_off, mark_answered
from helpdeskly.metrics import METRICS_ENDPOINT_VARIABLE, open_metrics
from helpdeskly.pricing import Bill
from helpdeskly.unanswered import add_message

ALERTS = Path(__file__).parent.parent / "sandbox" / "alerts.yml"
NOTHING_HAPPENED = {
    ("helpdeskly.cost.dollars", "Reply"): 0,
    ("helpdeskly.cost.dollars", "Ticket"): 0,
    ("helpdeskly.replies", "answered"): 0,
    ("helpdeskly.replies", "failed"): 0,
    ("helpdeskly.tool.failures", "find_order"): 0,
    ("helpdeskly.tool.failures", "track_shipment"): 0,
    ("helpdeskly.tool.failures", "check_return"): 0,
    ("helpdeskly.tool.failures", "change_delivery_address"): 0,
    ("helpdeskly.tool.failures", "refund_order"): 0,
    ("helpdeskly.tool.failures", "hand_off_to_team"): 0,
    ("helpdeskly.messages.longest_wait",): 0,
    ("helpdeskly.handoffs.open",): 0,
}


@pytest.fixture
def conn():
    with closing(storage.connect()) as conn:
        yield conn


def test_every_number_is_sent_before_anything_happens(numbers, conn):
    with open_metrics():
        assert numbers.metrics == NOTHING_HAPPENED


def test_the_metrics_count_replies_and_tools_that_fail(numbers, conn):
    with open_metrics() as metrics:
        metrics.reply_ended(answered=True)
        metrics.reply_ended(answered=True)
        metrics.reply_ended(answered=False)
        metrics.tool_failed("refund_order")

    assert numbers.metrics == {
        **NOTHING_HAPPENED,
        ("helpdeskly.replies", "answered"): 2,
        ("helpdeskly.replies", "failed"): 1,
        ("helpdeskly.tool.failures", "refund_order"): 1,
    }


def test_the_metrics_add_up_the_cost_and_the_waits(numbers, conn):
    with open_metrics() as metrics:
        for seconds in (2.5, 40):
            metrics.first_text_after(seconds)
        metrics.spent(Bill({"Reply": Decimal("0.25"), "Ticket": Decimal("0.125")}))
        metrics.spent(Bill({"Reply": Decimal("0.5")}))

    assert numbers.metrics == {
        **NOTHING_HAPPENED,
        ("helpdeskly.cost.dollars", "Reply"): 0.75,
        ("helpdeskly.cost.dollars", "Ticket"): 0.125,
        ("helpdeskly.reply.first_text",): 2,
    }


def test_the_metrics_say_what_waits_for_claude_and_for_a_person(numbers, conn):
    for seconds in (90, 400):
        message = add_message(conn, f"conversation-{seconds}", "Where is my order?")
        with conn:
            conn.execute(
                "UPDATE web_messages SET stored_at = datetime('now', ?) WHERE id = ?",
                (f"-{seconds} seconds", message.id),
            )
    for order_number in (1042, 1043, 1044):
        hand_off(conn, "conversation-1", "a@example.com", order_number, "Late.")
    mark_answered(conn, 1)

    with open_metrics():
        pass

    waited = numbers.metrics[("helpdeskly.messages.longest_wait",)]
    assert 400 <= waited < 430
    assert numbers.metrics[("helpdeskly.handoffs.open",)] == 2


def test_the_metrics_are_sent_again_and_again(numbers, conn, monkeypatch):
    monkeypatch.setattr("helpdeskly.metrics.EXPORT_EVERY_SECONDS", 0.05)
    with open_metrics():
        deadline = time.monotonic() + 10
        while len(numbers.metrics_received) < 3:
            assert time.monotonic() < deadline, "The metrics were not sent"
            time.sleep(0.01)


def test_the_metrics_never_stop_the_shop(numbers, conn):
    numbers.stop()

    with open_metrics() as metrics:
        metrics.reply_ended(answered=True)


def test_nothing_is_sent_until_someone_says_where(conn, monkeypatch):
    monkeypatch.delenv(METRICS_ENDPOINT_VARIABLE, raising=False)

    with open_metrics() as metrics:
        metrics.reply_ended(answered=True)


def test_each_metric_has_an_alert_that_watches_it(numbers, conn):
    with open_metrics() as metrics:
        metrics.first_text_after(1)

    # Prometheus names them in its own way: the unit and the kind go at the end.
    ends = {
        "longest_wait": "_seconds",
        "first_text": "_seconds",
        "replies": "_total",
        "failures": "_total",
        "dollars": "_total",
    }
    names = {
        name.replace(".", "_") + ends.get(name.split(".")[-1], "")
        for name, *_ in numbers.metrics
    }
    watched = re.findall(r"helpdeskly_\w+?(?=_bucket|_count|\b)", ALERTS.read_text())
    assert set(watched) == names