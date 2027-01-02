"""The metrics of the chat page: what they count, and that the alerts use them."""

import re
import time
from decimal import Decimal
from pathlib import Path

import pytest

from helpdeskly.chat.unanswered import add_message
from helpdeskly.db import storage
from helpdeskly.observability.pricing import Bill
from helpdeskly.shop.handoffs import hand_off, mark_answered
from helpdeskly.web.metrics import METRICS_ENDPOINT_VARIABLE, open_metrics

ALERTS = Path(__file__).parent.parent / "deploy" / "monitoring" / "alerts.yml"
NOTHING_HAPPENED = {
    ("helpdeskly.cost.dollars", "Reply"): 0,
    ("helpdeskly.cost.dollars", "Ticket"): 0,
    ("helpdeskly.replies", "answered"): 0,
    ("helpdeskly.replies", "failed"): 0,
    ("helpdeskly.replies.slow",): 0,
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
def db():
    with storage.open_database() as db:
        yield db


def test_every_number_is_sent_before_anything_happens(numbers, db):
    with open_metrics(db):
        assert numbers.metrics == NOTHING_HAPPENED


def test_the_metrics_count_replies_and_tools_that_fail(numbers, db):
    with open_metrics(db) as metrics:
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


def test_the_metrics_add_up_the_cost_and_the_slow_replies(numbers, db):
    with open_metrics(db) as metrics:
        for seconds in (2.5, 40):
            metrics.first_text_after(seconds)
        metrics.spent(Bill({"Reply": Decimal("0.25"), "Ticket": Decimal("0.125")}))
        metrics.spent(Bill({"Reply": Decimal("0.5")}))

    assert numbers.metrics == {
        **NOTHING_HAPPENED,
        ("helpdeskly.cost.dollars", "Reply"): 0.75,
        ("helpdeskly.cost.dollars", "Ticket"): 0.125,
        ("helpdeskly.replies.slow",): 1,
    }


def test_the_metrics_say_what_waits_for_claude_and_for_a_person(numbers, db):
    for seconds in (90, 400):
        add_message(db, f"conversation-{seconds}", "Where is my order?")
        with db.connection() as conn:
            conn.execute(
                "UPDATE web_messages SET stored_at = now() + %s::interval "
                "WHERE session_id = %s",
                (f"-{seconds} seconds", f"conversation-{seconds}"),
            )
    for order_number in (1042, 1043, 1044):
        hand_off(db, "conversation-1", "a@example.com", order_number, "Late.")
    mark_answered(db, 1)

    with open_metrics(db):
        pass

    waited = numbers.metrics[("helpdeskly.messages.longest_wait",)]
    assert 400 <= waited < 430
    assert numbers.metrics[("helpdeskly.handoffs.open",)] == 2


def test_the_metrics_are_sent_again_and_again(numbers, db, monkeypatch):
    monkeypatch.setattr("helpdeskly.web.metrics.EXPORT_EVERY_SECONDS", 0.05)
    with open_metrics(db):
        deadline = time.monotonic() + 10
        while len(numbers.metrics_received) < 3:
            assert time.monotonic() < deadline, "The metrics were not sent"
            time.sleep(0.01)


def test_the_metrics_never_stop_the_shop(numbers, db):
    numbers.stop()

    with open_metrics(db) as metrics:
        metrics.reply_ended(answered=True)


def test_nothing_is_sent_until_someone_says_where(db, monkeypatch):
    monkeypatch.delenv(METRICS_ENDPOINT_VARIABLE, raising=False)

    with open_metrics(db) as metrics:
        metrics.reply_ended(answered=True)


def test_each_metric_has_an_alert_that_watches_it(numbers, db):
    with open_metrics(db):
        pass

    # Prometheus names them in its own way: the unit and the kind go at the end.
    ends = {
        "longest_wait": "_seconds",
        "replies": "_total",
        "slow": "_total",
        "failures": "_total",
        "dollars": "_total",
    }
    names = {
        name.replace(".", "_") + ends.get(name.split(".")[-1], "")
        for name, *_ in numbers.metrics
    }
    assert set(re.findall(r"helpdeskly_\w+", ALERTS.read_text())) == names