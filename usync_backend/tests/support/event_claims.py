"""The claim page of something listed, and filing an Event Claim."""

from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.event_images import picture
from tests.support.responses import json_object


async def claim_page(client: httpx.AsyncClient, event_id: object, host: Account) -> dict[str, Any]:
    return json_object(
        await client.get(f"/host/event-claims/events/{event_id}", headers=host.headers)
    )


async def file_claim(
    client: httpx.AsyncClient, event_id: object, host: Account, *, proof: bytes | None = None
) -> httpx.Response:
    """
    ::param proof the picture's file, a valid one unless told otherwise
    """

    return await client.post(
        "/host/event-claims",
        data={
            "event_id": str(event_id),
            "role": "organizer",
            "description": "I run this event with the same crew every year.",
            "contact_method": "discord",
            "contact": "fragfest",
        },
        files={"proof": ("proof.png", picture() if proof is None else proof, "image/png")},
        headers=host.headers,
    )
