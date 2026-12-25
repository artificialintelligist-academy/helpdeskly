"""A fake Stripe for the tests, answering the real Stripe SDK without the network."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import stripe

from helpdeskly.payments import APPROVAL_REQUIRED

STRIPE_TEST_KEY = "rk_test_helpdeskly-made-up-key"


@dataclass(frozen=True)
class StripeRequest:
    """A request the SDK sent: its method, path, parameters and idempotency key."""

    method: str
    path: str
    params: dict[str, str]
    idempotency_key: str | None


class FakeStripe(stripe.HTTPClient):
    """Stripe's payments and refunds, kept in memory.

    The Stripe SDK lets a client bring its own HTTP client: this one answers
    every request itself, like Stripe would, and keeps the requests for the
    tests to check. With decline_cards set, every card is declined. With
    approval_required set, a refund is held for a person to approve, as an
    approval rule does with an agent key.
    """

    name = "fake-stripe"

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[StripeRequest] = []
        self.payment_intents: dict[str, dict[str, Any]] = {}
        self.charges: dict[str, dict[str, Any]] = {}
        self.decline_cards = False
        self.approval_required = False
        self._replies: dict[str, tuple[str, int]] = {}

    def client(self) -> stripe.StripeClient:
        """A Stripe client whose requests this fake answers."""
        return stripe.StripeClient(STRIPE_TEST_KEY, http_client=self)

    def add_payment(self, amount_cents: int, currency: str = "eur") -> str:
        """Record a payment as if a customer had paid, and return its id."""
        number = len(self.payment_intents) + 1
        intent_id, charge_id = f"pi_test_{number}", f"ch_test_{number}"
        self.charges[charge_id] = {
            "id": charge_id,
            "object": "charge",
            "amount": amount_cents,
            "amount_refunded": 0,
        }
        self.payment_intents[intent_id] = {
            "id": intent_id,
            "object": "payment_intent",
            "amount": amount_cents,
            "currency": currency,
            "status": "succeeded",
            "latest_charge": charge_id,
        }
        return intent_id

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None,
        post_data: Any = None,
        *,
        _usage: list[str] | None = None,
    ) -> tuple[str, int, Mapping[str, str]]:
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query or (post_data or "")))
        key = (headers or {}).get("Idempotency-Key")
        self.requests.append(StripeRequest(method, parts.path, params, key))
        if key is not None and key in self._replies:
            body, status = self._replies[key]
        else:
            body, status = self._answer(method, parts.path, params)
            if key is not None:
                self._replies[key] = (body, status)
        return body, status, {"Request-Id": "req_test"}

    def _answer(
        self, method: str, path: str, params: dict[str, str]
    ) -> tuple[str, int]:
        if method == "post" and path == "/v1/payment_intents":
            if self.decline_cards:
                error = {
                    "type": "card_error",
                    "code": "card_declined",
                    "message": "Your card was declined.",
                }
                return json.dumps({"error": error}), 402
            intent_id = self.add_payment(int(params["amount"]), params["currency"])
            return json.dumps(self.payment_intents[intent_id]), 200
        if method == "get" and path.startswith("/v1/payment_intents/"):
            intent = dict(self.payment_intents[path.rsplit("/", 1)[1]])
            intent["latest_charge"] = self.charges[intent["latest_charge"]]
            return json.dumps(intent), 200
        if method == "post" and path == "/v1/refunds":
            return self._refund(params)
        return json.dumps({"error": {"type": "invalid_request_error"}}), 404

    def _refund(self, params: dict[str, str]) -> tuple[str, int]:
        if self.approval_required:
            error = {
                "type": "invalid_request_error",
                "code": APPROVAL_REQUIRED,
                "message": "This action requires approval.",
            }
            return json.dumps({"error": error}), 400
        intent = self.payment_intents[params["payment_intent"]]
        charge = self.charges[intent["latest_charge"]]
        charge["amount_refunded"] += int(params["amount"])
        refund = {
            "id": f"re_test_{len(self.requests)}",
            "object": "refund",
            "amount": int(params["amount"]),
            "status": "succeeded",
        }
        return json.dumps(refund), 200

    def close(self) -> None:
        pass