from dataclasses import replace

import pytest
from fake_stripe import FakeStripe, StripeRequest

from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.shop.orders import get_order, orders_without_payment
from helpdeskly.shop.payments import (
    PaymentMismatch,
    Refund,
    RefundNotMade,
    RefundStatus,
    StripePayments,
    pay,
)
from helpdeskly.shop.seed import TEST_ORDERS

ORDER_1045 = next(order for order in TEST_ORDERS if order.number == 1045)


def paid_1045(stripe, amount_cents=ORDER_1045.total_cents):
    """Order 1045 as the shop keeps it once paid in the fake Stripe."""
    return replace(ORDER_1045, payment_id=stripe.add_payment(amount_cents))


def test_pay_charges_the_order_total_to_the_test_card_once():
    stripe = FakeStripe()

    payment_id = pay(stripe.client(), ORDER_1045)

    assert payment_id == "pi_test_1"
    assert stripe.requests == [
        StripeRequest(
            "post",
            "/v1/payment_intents",
            {
                "amount": "950",
                "currency": "eur",
                "payment_method": "pm_card_visa",
                "confirm": "true",
                "automatic_payment_methods[enabled]": "true",
                "automatic_payment_methods[allow_redirects]": "never",
                "metadata[order_number]": "1045",
            },
            "pay-order-1045",
        )
    ]


def test_refund_gives_back_the_whole_order_once():
    stripe = FakeStripe()
    order = paid_1045(stripe)

    refund = StripePayments(stripe.client()).refund(order)

    assert refund == Refund(RefundStatus.REFUNDED, 950)
    assert stripe.requests[-1] == StripeRequest(
        "post",
        "/v1/refunds",
        {
            "payment_intent": "pi_test_1",
            "amount": "950",
            "metadata[order_number]": "1045",
        },
        "refund-pi_test_1",
    )


def test_refund_says_when_stripe_already_refunded_the_payment():
    stripe = FakeStripe()
    order = paid_1045(stripe)
    payments = StripePayments(stripe.client())
    payments.refund(order)

    refund = payments.refund(order)

    assert refund == Refund(RefundStatus.ALREADY_REFUNDED, 950)
    assert [request.path for request in stripe.requests].count("/v1/refunds") == 1


def held_1045(stripe):
    """Order 1045 once its refund waits for a person, and the shop's payments."""
    stripe.approval_required = True
    order = paid_1045(stripe)
    payments = StripePayments(stripe.client())
    refund = payments.refund(order)
    return payments, replace(order, approval_request_id=refund.approval_request_id)


def refunds_asked(stripe):
    """The idempotency keys of the refunds Stripe was asked to make."""
    return [
        request.idempotency_key
        for request in stripe.requests
        if request.path == "/v1/refunds"
    ]


def test_refund_waits_when_stripe_needs_a_person_to_approve_it():
    stripe = FakeStripe()
    stripe.approval_required = True

    refund = StripePayments(stripe.client()).refund(paid_1045(stripe))

    assert refund == Refund(RefundStatus.PENDING_APPROVAL, 950, "apreq_test_1")
    assert stripe.charges["ch_test_1"]["amount_refunded"] == 0
    assert stripe.requests[-1] == StripeRequest(
        "post",
        "/v2/core/approval_requests/apreq_test_1",
        {
            "reason": "Order 1045, placed on 2026-12-01, is cancelled and will "
            "not be sent. The customer asked for their money back: 9.50 EUR, "
            "the whole order."
        },
        None,
        "2026-12-16.preview",
    )


def test_refund_waits_even_when_the_reason_cannot_be_added(caplog):
    stripe = FakeStripe()
    stripe.approval_required = True
    stripe.reject_reasons = True

    refund = StripePayments(stripe.client()).refund(paid_1045(stripe))

    assert refund == Refund(RefundStatus.PENDING_APPROVAL, 950, "apreq_test_1")
    assert "Approval request apreq_test_1 has no reason." in caplog.text


@pytest.mark.parametrize("status", ["requires_review", "approved"])
def test_refund_keeps_waiting_without_asking_stripe_again(status):
    stripe = FakeStripe()
    payments, order = held_1045(stripe)
    stripe.review("apreq_test_1", status)

    refund = payments.refund(order)

    assert refund == Refund(RefundStatus.PENDING_APPROVAL, 950, "apreq_test_1")
    assert refunds_asked(stripe) == ["refund-pi_test_1"]


def test_refund_says_when_the_team_approved_it():
    stripe = FakeStripe()
    payments, order = held_1045(stripe)
    stripe.review("apreq_test_1", "succeeded")

    assert payments.refund(order) == Refund(RefundStatus.ALREADY_REFUNDED, 950)


def test_a_rejected_refund_stays_rejected():
    stripe = FakeStripe()
    payments, order = held_1045(stripe)
    stripe.review("apreq_test_1", "rejected")

    refund = payments.refund(order)

    assert refund == Refund(RefundStatus.REJECTED, 950, "apreq_test_1")
    assert refunds_asked(stripe) == ["refund-pi_test_1"]


@pytest.mark.parametrize("status", ["expired", "canceled"])
def test_refund_asks_again_when_nobody_decided_in_time(status):
    stripe = FakeStripe()
    payments, order = held_1045(stripe)
    stripe.review("apreq_test_1", status)

    refund = payments.refund(order)

    assert refund == Refund(RefundStatus.PENDING_APPROVAL, 950, "apreq_test_2")
    assert refunds_asked(stripe) == [
        "refund-pi_test_1",
        "refund-pi_test_1-after-apreq_test_1",
    ]


def test_refund_fails_when_stripe_could_not_make_an_approved_refund():
    stripe = FakeStripe()
    payments, order = held_1045(stripe)
    stripe.review("apreq_test_1", "failed")

    with pytest.raises(RefundNotMade, match="apreq_test_1 is failed"):
        payments.refund(order)


def test_refund_refuses_a_payment_of_another_amount():
    stripe = FakeStripe()
    order = paid_1045(stripe, amount_cents=31150)

    with pytest.raises(PaymentMismatch):
        StripePayments(stripe.client()).refund(order)

    assert [request.path for request in stripe.requests] == [
        "/v1/payment_intents/pi_test_1"
    ]


def test_refund_refuses_an_order_without_a_payment():
    stripe = FakeStripe()

    with pytest.raises(PaymentMismatch):
        StripePayments(stripe.client()).refund(ORDER_1045)

    assert stripe.requests == []


def test_pay_test_orders_pays_each_order_once_and_keeps_its_payment(capsys):
    main(["seed"])
    stripe = FakeStripe()
    capsys.readouterr()

    first = main(["pay-test-orders"], stripe_client=stripe.client())
    first_output = capsys.readouterr().out
    second = main(["pay-test-orders"], stripe_client=stripe.client())

    assert (first, second) == (0, 0)
    assert first_output == (
        "Paid order 1042: 52.30 EUR with pi_test_1.\n"
        "Paid order 1043: 15.90 EUR with pi_test_2.\n"
        "Paid order 1044: 311.50 EUR with pi_test_3.\n"
        "Paid order 1045: 9.50 EUR with pi_test_4.\n"
        "Paid order 1046: 299.00 EUR with pi_test_5.\n"
    )
    assert capsys.readouterr().out == (
        "Every order already has a payment, nothing to pay.\n"
    )
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1045).payment_id == "pi_test_4"


def test_pay_test_orders_needs_the_checkout_key(monkeypatch, capsys):
    monkeypatch.delenv("STRIPE_CHECKOUT_KEY", raising=False)

    exit_code = main(["pay-test-orders"])

    assert exit_code == 1
    assert capsys.readouterr().err.startswith("STRIPE_CHECKOUT_KEY: missing\n")


def test_pay_test_orders_stops_when_stripe_declines_a_payment(capsys):
    main(["seed"])
    stripe = FakeStripe()
    stripe.decline_cards = True

    exit_code = main(["pay-test-orders"], stripe_client=stripe.client())

    assert exit_code == 1
    assert capsys.readouterr().err == (
        "Stripe could not pay order 1042: [req_test] Your card was declined.\n"
    )
    with storage.open_database() as db:
        assert len(orders_without_payment(db)) == 5