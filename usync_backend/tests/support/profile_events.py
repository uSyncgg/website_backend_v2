"""A host profile's events, as its public profile page lists them."""

from typing import Any

import httpx

from tests.support.responses import as_object, json_object


def profile_events_url(profile_public_id: str) -> str:
    return f"/events/by-host/{profile_public_id}"


async def profile_events(
    client: httpx.AsyncClient, profile_public_id: str, *, page_size: int = 50
) -> list[dict[str, Any]]:
    """The events on every page of the list, as a visitor who isn't signed in sees them."""

    events: list[dict[str, Any]] = []
    params: dict[str, str | int] = {"limit": page_size}
    while True:
        page = json_object(await client.get(profile_events_url(profile_public_id), params=params))
        assert len(page["events"]) <= page_size
        events += [as_object(event) for event in page["events"]]
        if page["nextCursor"] is None:
            return events
        params["cursor"] = page["nextCursor"]
