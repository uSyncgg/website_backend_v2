"""The listed events an account owns, as its Event Dashboard lists them."""

from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.responses import every_page_of_events

OWN_LISTED = "/events/listed"


async def own_listed(
    client: httpx.AsyncClient, account: Account, *, page_size: int = 50, only: str | None = None
) -> list[dict[str, Any]]:
    """
    The events on every page of the account's list.

    ::param only "current" or "finished", or None for both
    """

    return await every_page_of_events(
        client,
        OWN_LISTED,
        page_size=page_size,
        params={"only": only} if only is not None else None,
        headers=account.headers,
    )


async def own_listing_to_edit(
    client: httpx.AsyncClient, account: Account, event_id: object
) -> httpx.Response:
    """What the owner's edit page starts with."""

    return await client.get(f"/events/{event_id}/listing", headers=account.headers)
