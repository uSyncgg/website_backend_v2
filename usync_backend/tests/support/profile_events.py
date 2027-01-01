"""A host profile's events, as its public profile page lists them."""

from typing import Any

import httpx

from tests.support.responses import every_page_of_events


def profile_events_url(profile_public_id: str) -> str:
    return f"/events/by-host/{profile_public_id}"


async def profile_events(
    client: httpx.AsyncClient, profile_public_id: str, *, page_size: int = 50
) -> list[dict[str, Any]]:
    """The events on every page of the list, as a visitor who isn't signed in sees them."""

    return await every_page_of_events(
        client, profile_events_url(profile_public_id), page_size=page_size
    )
