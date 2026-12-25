"""The shop's payments, which live in Stripe: paying for an order and refunding it."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import stripe

from helpdeskly.orders import Order

# The key Helpdeskly refunds with: an agent key that can only read payments
# and refund them.
STRIPE_KEY_VARIABLE = "STRIPE_API_KEY"
# The key of the shop's checkout, which takes the payments. Only the command
# that pays for the test orders uses it.
CHECKOUT_KEY_VARIABLE = "STRIPE_CHECKOUT_KEY"
CURRENCY = "eur"
# Stripe's card for tests that is always accepted.
TEST_CARD = "pm_card_visa"
MAX_NETWORK_RETRIES = 2
# The error Stripe answers with when an approval rule holds an action of an
# agent key until a person of the team approves it.
APPROVAL_REQUIRED = "approval_required"


class RefundStatus(StrEnum):
    REFUNDED = "refunded"
    PENDING_APPROVAL = "pending_approval"
    ALREADY_REFUNDED = "already_refunded"


@dataclass(frozen=True)
class Refund:
    """What became of a refund of an order, and how much it gives back."""

    status: RefundStatus
    amount_cents: int


class PaymentMismatch(Exception):
    """The payment in Stripe is not the one the order says it was paid with."""


class Payments(Protocol):
    """Where the shop's payments are refunded."""

    def refund(self, order: Order) -> Refund:
        """Give the customer back what they paid for the order."""
        ...


def make_stripe_client(api_key: str) -> stripe.StripeClient:
    """A Stripe client that retries the requests that fail on the way."""
    return stripe.StripeClient(api_key, max_network_retries=MAX_NETWORK_RETRIES)


class StripePayments:
    """The shop's payments in Stripe, with the key Helpdeskly refunds with."""

    def __init__(self, client: stripe.StripeClient) -> None:
        self._client = client

    def refund(self, order: Order) -> Refund:
        """Refund the whole order, once, and say what Stripe did.

        Stripe is where a refund is known, so it is asked first whether the
        payment already has one. The idempotency key names the order: if the
        request is sent again, Stripe answers with the refund it already made
        instead of making another. An agent key's refund can wait for a person
        of the team to approve it, and then Stripe makes it on its own.
        """
        if order.payment_id is None:
            raise PaymentMismatch(f"Order {order.number} has no payment.")
        intent = self._client.v1.payment_intents.retrieve(
            order.payment_id, {"expand": ["latest_charge"]}
        )
        charge = intent.latest_charge
        if (
            intent.status != "succeeded"
            or intent.amount != order.total_cents
            or intent.currency != CURRENCY
            or not isinstance(charge, stripe.Charge)
        ):
            raise PaymentMismatch(
                f"Payment {intent.id} does not match order {order.number}."
            )
        if charge.amount_refunded:
            return Refund(RefundStatus.ALREADY_REFUNDED, charge.amount_refunded)
        try:
            refund = self._client.v1.refunds.create(
                {
                    "payment_intent": intent.id,
                    "amount": order.total_cents,
                    "metadata": {"order_number": str(order.number)},
                },
                {"idempotency_key": f"refund-order-{order.number}"},
            )
        except stripe.StripeError as error:
            if error.error is not None and error.error.code == APPROVAL_REQUIRED:
                return Refund(RefundStatus.PENDING_APPROVAL, order.total_cents)
            raise
        return Refund(RefundStatus.REFUNDED, refund.amount)


def pay(client: stripe.StripeClient, order: Order) -> str:
    """Pay for the order with Stripe's test card and return the payment's id.

    It is what the shop's checkout does when a customer pays. The
    idempotency key names the order, so a request sent again cannot charge
    the order twice.
    """
    intent = client.v1.payment_intents.create(
        {
            "amount": order.total_cents,
            "currency": CURRENCY,
            "payment_method": TEST_CARD,
            "confirm": True,
            "automatic_payment_methods": {
                "enabled": True,
                "allow_redirects": "never",
            },
            "metadata": {"order_number": str(order.number)},
        },
        {"idempotency_key": f"pay-order-{order.number}"},
    )
    return intent.id