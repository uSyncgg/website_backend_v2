"""Listed events uSync staff post, which have no owner and no host profile, and editing any."""

from typing import Any

import httpx

from tests.support.accounts import Account, create_staff
from tests.support.address_search import reference_to, search_address_as_staff
from tests.support.event_drafts import (
    LISTED,
    LISTED_CONVENTION,
    LISTED_LAN,
    LISTED_TOURNAMENT,
)
from tests.support.listings import AUTUMN_LEAGUE_PAGE
from tests.support.responses import json_object


def _as_staff_send(form: dict[str, Any]) -> dict[str, Any]:
    """A host's form, without what only a Draft Event has."""

    return {key: value for key, value in form.items() if key != "hosting"}


# Complete but for the match picked for their address.
STAFF_LAN = _as_staff_send(LISTED_LAN)
STAFF_CONVENTION = _as_staff_send(LISTED_CONVENTION)
# Only staff post leagues, so there's no host's form for one. Its bullet stands in for a fee.
STAFF_LEAGUE: dict[str, Any] = {
    "eventType": "league",
    "name": "Autumn League",
    "game": "halo",
    "externalUrl": LISTED["externalUrl"],
    "region": "North America",
    "leagueType": "standard",
    "seasons": ["fall"],
    "feeDetails": ["Team Fee: $100"],
}
STAFF_TOURNAMENT = _as_staff_send(LISTED_TOURNAMENT)
# On a field of the form that a listing's owner can't change.
ONLY_STAFF = "Only uSync staff can change this."
BY_HAND = {"city": "Columbus", "state": "OH", "timezone": "America/New_York"}


async def post_listing(
    client: httpx.AsyncClient, staff: Account, form: dict[str, Any]
) -> httpx.Response:
    """
    Posts exactly this form. Merge BY_HAND into one with an address, or give it the reference of a
    match.
    """

    return await client.post("/admin/events", json=form, headers=staff.headers)


async def posted_listing(
    client: httpx.AsyncClient, staff: Account, form: dict[str, Any]
) -> dict[str, Any]:
    """post_listing, for a form nothing is wrong with and the first match for its address."""

    reference = await reference_to(client, staff, form["address"], search=search_address_as_staff)
    return json_object(await post_listing(client, staff, form | {"reference": reference}), 201)


async def posted_league(
    client: httpx.AsyncClient, staff: Account, **fields: object
) -> dict[str, Any]:
    """
    The Autumn League, at AUTUMN_LEAGUE_PAGE.

    ::param fields any that differ from STAFF_LEAGUE, as the API names them
    """

    return json_object(await post_listing(client, staff, STAFF_LEAGUE | fields), 201)


async def league_page(client: httpx.AsyncClient) -> dict[str, Any]:
    return json_object(await client.get(AUTUMN_LEAGUE_PAGE))


async def edit_listing(
    client: httpx.AsyncClient, account: Account, event_id: object, **changes: Any
) -> httpx.Response:
    """Its owner or uSync staff change only these fields of a listed event, named as in the form."""

    return await client.patch(f"/events/{event_id}", json=changes, headers=account.headers)


async def listing_to_edit(
    client: httpx.AsyncClient, staff: Account, event_id: object
) -> httpx.Response:
    """What staff can edit of a listed event, as it is now."""

    return await client.get(f"/admin/events/{event_id}", headers=staff.headers)


async def as_it_is(client: httpx.AsyncClient, event_id: object) -> dict[str, Any]:
    """listing_to_edit, as staff made for it."""

    return json_object(await listing_to_edit(client, await create_staff(), event_id))


async def find_listings(client: httpx.AsyncClient, staff: Account, name: str) -> httpx.Response:
    return await client.get("/admin/events/search", params={"name": name}, headers=staff.headers)
