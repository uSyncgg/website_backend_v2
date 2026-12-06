from typing import Any, NotRequired, TypedDict

import stripe
from fastapi import HTTPException

from app.services import STRIPE_WEBHOOK_SECRET


class StripeEventObject(TypedDict):
    """
    The fields uSync reads from the PaymentIntent, Charge, Dispute or Refund a webhook is about.
    Which ones are there depends on the kind of object.
    """

    id: NotRequired[str]
    payment_intent: NotRequired[str | None]
    # Charges: whether all of it was refunded, and how much was so far.
    refunded: NotRequired[bool]
    amount_refunded: NotRequired[int]
    status: NotRequired[str | None]
    metadata: NotRequired[dict[str, str] | None]


class StripeEvent(TypedDict):
    """
    A webhook Stripe sent us.
    """

    type: str
    object: StripeEventObject


def read_stripe_event(payload: bytes, signature: str | None) -> StripeEvent:
    """
    Check that a webhook came from Stripe, and narrow it to the fields uSync reads.

    ::param payload the request body
    ::param signature the stripe-signature header, or None if it wasn't sent

    ::return the event (400 if the signature is wrong)
    """

    try:
        event: stripe.Event = stripe.Webhook.construct_event(  # type: ignore[no-untyped-call]  # stripe ships it without types
            payload, signature, STRIPE_WEBHOOK_SECRET
        )
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    # Stripe's objects aren't dicts (no .get()).
    return {"type": event["type"], "object": _narrow(event["data"]["object"].to_dict())}


def _narrow(data: dict[str, Any]) -> StripeEventObject:
    """
    Copies fields without checking their values: every subscribed event type comes through here,
    and one uSync ignores must not fail over a field it never uses.
    """

    narrowed: StripeEventObject = {}
    if "id" in data:
        narrowed["id"] = data["id"]
    if "payment_intent" in data:
        narrowed["payment_intent"] = data["payment_intent"]
    if "refunded" in data:
        narrowed["refunded"] = data["refunded"]
    if "amount_refunded" in data:
        narrowed["amount_refunded"] = data["amount_refunded"]
    if "status" in data:
        narrowed["status"] = data["status"]
    if "metadata" in data:
        narrowed["metadata"] = data["metadata"]
    return narrowed
