"""The listed events an account owns, as its Event Dashboard lists them."""

from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.responses import as_object, json_object

OWN_LISTED = "/events/listed"


async def own_listed(
    client: httpx.AsyncClient, account: Account, *, page_size: int = 50, only: str | None = None
) -> list[dict[str, Any]]:
    """
    The events on every page of the account's list.

    ::param only "current" or "finished", or None for both
    """

    events: list[dict[str, Any]] = []
    params: dict[str, str | int] = {"limit": page_size}
    if only is not None:
        params["only"] = only
    while True:
        page = json_object(await client.get(OWN_LISTED, params=params, headers=account.headers))
        assert len(page["events"]) <= page_size
        events += [as_object(event) for event in page["events"]]
        if page["nextCursor"] is None:
            return events
        params["cursor"] = page["nextCursor"]


async def own_listing_to_edit(
    client: httpx.AsyncClient, account: Account, event_id: object
) -> httpx.Response:
    """What the owner's edit page starts with."""

    return await client.get(f"/events/{event_id}/listing", headers=account.headers)
