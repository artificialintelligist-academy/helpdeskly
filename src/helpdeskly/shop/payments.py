"""The shop's payments, which live in Stripe: paying for an order and refunding it."""

import logging
import os
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import stripe

from helpdeskly.shop.orders import Order, format_price

# The key Helpdeskly refunds with: an agent key that can only read payments
# and refund them.
STRIPE_KEY_VARIABLE = "STRIPE_API_KEY"
# The key of the shop's checkout, which takes the payments. Only the command
# that pays for the test orders uses it.
CHECKOUT_KEY_VARIABLE = "STRIPE_CHECKOUT_KEY"
# Where Stripe's API is, when it is not called directly: in the sandbox, a
# gateway that adds the key.
STRIPE_URL_VARIABLE = "HELPDESKLY_STRIPE_URL"
CURRENCY = "eur"
# Stripe's card for tests that is always accepted.
TEST_CARD = "pm_card_visa"
MAX_NETWORK_RETRIES = 2
# The error Stripe answers with when an approval rule holds an action of an
# agent key until a person of the team approves it.
APPROVAL_REQUIRED = "approval_required"
# Stripe's API for approval requests is a public preview: the stable package
# has no methods for it, and each request must name a preview version.
APPROVALS_PATH = "/v2/core/approval_requests"
APPROVALS_VERSION = "2026-12-16.preview"
# What an approval request can be, in Stripe's words, while nobody has refused
# it, and once it has lapsed without anybody deciding.
WAITING = ("requires_review", "approved")
REJECTED = "rejected"
LAPSED = ("expired", "canceled")

logger = logging.getLogger(__name__)


class RefundStatus(StrEnum):
    REFUNDED = "refunded"
    PENDING_APPROVAL = "pending_approval"
    REJECTED = "rejected"
    ALREADY_REFUNDED = "already_refunded"


@dataclass(frozen=True)
class Refund:
    """What became of a refund of an order, and how much it gives back.

    approval_request_id names the request a person of the team decides on,
    when the refund needs one.
    """

    status: RefundStatus
    amount_cents: int
    approval_request_id: str | None = None


class PaymentMismatch(Exception):
    """The payment in Stripe is not the one the order says it was paid with."""


class RefundNotMade(Exception):
    """Stripe closed the approval request, but the money was not given back."""


class Payments(Protocol):
    """Where the shop's payments are refunded."""

    def refund(self, order: Order) -> Refund:
        """Give the customer back what they paid for the order."""
        ...


def make_stripe_client(api_key: str) -> stripe.StripeClient:
    """A Stripe client that retries the requests that fail on the way."""
    url = os.environ.get(STRIPE_URL_VARIABLE)
    return stripe.StripeClient(
        api_key,
        max_network_retries=MAX_NETWORK_RETRIES,
        base_addresses={"api": url} if url else None,
    )


class StripePayments:
    """The shop's payments in Stripe, with the key Helpdeskly refunds with."""

    def __init__(self, client: stripe.StripeClient) -> None:
        self._client = client

    def refund(self, order: Order) -> Refund:
        """Refund the whole order, once, and say what Stripe did.

        Stripe is where a refund is known, so it is asked first whether the
        payment already has one. The idempotency key names the payment: if the
        request is sent again, Stripe answers with the refund it already made
        instead of making another.

        Stripe's approval rules can hold a refund until a person of the team
        approves it, and then Stripe makes it on its own. Stripe repeats its
        first answer to a key, also after the person has decided, so the
        refund is not asked for again while there is a request: the request
        says how it is going. A rejected refund stays rejected. Only a request
        that nobody decided on in time is made again, with another key.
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
        idempotency_key = f"refund-{intent.id}"
        if (request_id := order.approval_request_id) is not None:
            request = self._approval_request("get", request_id)
            if request.status in WAITING:
                return Refund(
                    RefundStatus.PENDING_APPROVAL, order.total_cents, request_id
                )
            if request.status == REJECTED:
                return Refund(RefundStatus.REJECTED, order.total_cents, request_id)
            if request.status not in LAPSED:
                raise RefundNotMade(
                    f"Order {order.number} is not refunded, and its approval "
                    f"request {request_id} is {request.status}."
                )
            idempotency_key += f"-after-{request_id}"
        try:
            refund = self._client.v1.refunds.create(
                {
                    "payment_intent": intent.id,
                    "amount": order.total_cents,
                    "metadata": {"order_number": str(order.number)},
                },
                {"idempotency_key": idempotency_key},
            )
        except stripe.StripeError as error:
            if error.error is not None and error.error.code == APPROVAL_REQUIRED:
                request_id = error.error.approval_request_id
                self._explain(request_id, order)
                return Refund(
                    RefundStatus.PENDING_APPROVAL, order.total_cents, request_id
                )
            raise
        return Refund(RefundStatus.REFUNDED, refund.amount)

    def _explain(self, request_id: str, order: Order) -> None:
        """Tell the person who decides why the refund is asked for.

        The reason is written from the shop's own data, never by Claude or
        the customer, so nobody can talk the person into approving. Without a
        reason the request can still be decided on, so a failure is only
        logged.
        """
        try:
            self._approval_request("post", request_id, reason=approval_reason(order))
        except stripe.StripeError as error:
            logger.warning(
                "Approval request %s has no reason. %s", request_id, error
            )

    def _approval_request(
        self, method: str, request_id: str, **params: str
    ) -> stripe.StripeObject:
        """Read an approval request, or change it with a post."""
        response = self._client.raw_request(
            method,
            f"{APPROVALS_PATH}/{request_id}",
            stripe_version=APPROVALS_VERSION,
            **params,
        )
        return self._client.deserialize(response, api_mode="V2")


def approval_reason(order: Order) -> str:
    """Why the order can be refunded, for the person who approves the refund."""
    return (
        f"Order {order.number}, placed on {order.placed_on.isoformat()}, is "
        f"{order.status} and will not be sent. The customer asked for their "
        f"money back: {format_price(order.total_cents)}, the whole order."
    )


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