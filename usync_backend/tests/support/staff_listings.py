"""Listed events uSync staff post, which have no owner and no host profile."""

from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.address_search import reference_to, search_address_as_staff
from tests.support.event_drafts import (
    LISTED,
    LISTED_CONVENTION,
    LISTED_LAN,
    LISTED_TOURNAMENT,
)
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
