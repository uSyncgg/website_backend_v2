import hashlib
import hmac
import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl

import httpx

from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeStripe:
    """
    Stripe's PaymentIntents, kept by id in `payment_intents`. To put one in another state, such as
    mid-payment, edit it there: `payment_intents[id]["status"] = "processing"`.

    To fake more of Stripe's API, add to respond().
    """

    def __init__(self) -> None:
        self.payment_intents: dict[str, dict[str, Any]] = {}
        # Refuses this many creates, as Stripe does while another with the same key is unfinished.
        self.creates_to_refuse = 0
        # Runs once, after the next PaymentIntent is created but before the app hears back.
        self.during_next_create: Callable[[], Awaitable[None]] | None = None
        # Answers every call with a server error, as in an outage.
        self.down = False
        self._created_by_key: dict[str, dict[str, Any]] = {}

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if self.down:
            return _refused(500, "outage", "api_error")
        if (request.method, request.path) == ("POST", "/v1/payment_intents"):
            return self._create(request)
        if match := re.fullmatch(r"/v1/payment_intents/(\w+)(/cancel)?", request.path):
            intent = self.payment_intents.get(match[1])
            if intent is None:
                return _refused(404, "resource_missing")
            if request.method == "GET" and not match[2]:
                return OutsideResponse(200, intent)
            if request.method == "POST" and match[2]:
                return _cancel(intent)
        return None

    def _create(self, request: OutsideRequest) -> OutsideResponse:
        if self.creates_to_refuse > 0:
            self.creates_to_refuse -= 1
            return _refused(409, "idempotency_key_in_use", "idempotency_error")
        # Like Stripe: a repeated idempotency key gets the first PaymentIntent back.
        key = request.headers["idempotency-key"]
        if key not in self._created_by_key:
            form = dict(parse_qsl(request.body.decode()))
            number = len(self.payment_intents) + 1
            intent = {
                "id": f"pi_test{number}",
                "object": "payment_intent",
                "amount": int(form["amount"]),
                "currency": form["currency"],
                "client_secret": f"pi_test{number}_secret_test",
                "livemode": False,
                "metadata": {
                    name.removeprefix("metadata[").removesuffix("]"): value
                    for name, value in form.items()
                    if name.startswith("metadata[")
                },
                "status": "requires_payment_method",
            }
            self.payment_intents[intent["id"]] = intent
            self._created_by_key[key] = intent
        before_response, self.during_next_create = self.during_next_create, None
        return OutsideResponse(200, self._created_by_key[key], before_response)


def _cancel(intent: dict[str, Any]) -> OutsideResponse:
    if not intent["status"].startswith("requires_"):
        return _refused(400, "payment_intent_unexpected_state")
    intent["status"] = "canceled"
    return OutsideResponse(200, intent)


def _refused(status: int, code: str, error_type: str = "invalid_request_error") -> OutsideResponse:
    return OutsideResponse(status, {"error": {"type": error_type, "code": code, "message": code}})


async def send_webhook(
    client: httpx.AsyncClient,
    event_type: str,
    stripe_object: dict[str, Any],
    *,
    secret: str | None = None,
) -> httpx.Response:
    """
    Sends the app a webhook the way Stripe would, about a PaymentIntent, Charge, Dispute or Refund.
    """

    payload = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "created": int(time.time()),
            "data": {"object": stripe_object},
            "livemode": False,
            "type": event_type,
        }
    )
    timestamp = int(time.time())
    signature = hmac.new(
        (secret or os.environ["STRIPE_TEST_WEBHOOK_KEY"]).encode(),
        f"{timestamp}.{payload}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return await client.post(
        "/webhooks/stripe",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": f"t={timestamp},v1={signature}",
        },
    )


async def send_chargeback(
    client: httpx.AsyncClient, payment_intent: dict[str, Any], *, won: bool = False
) -> None:
    """Tells the app a payment was charged back or, if `won`, that uSync got the money back."""

    dispute = {
        "id": f"dp_{payment_intent['id']}",
        "object": "dispute",
        "amount": payment_intent["amount"],
        "charge": f"ch_{payment_intent['id']}",
        "payment_intent": payment_intent["id"],
        "status": "won" if won else "needs_response",
        "metadata": {},
    }
    what_happened = "funds_reinstated" if won else "funds_withdrawn"
    webhook = await send_webhook(client, f"charge.dispute.{what_happened}", dispute)
    assert webhook.status_code == 200
    assert webhook.json() == {"status": "ok"}
