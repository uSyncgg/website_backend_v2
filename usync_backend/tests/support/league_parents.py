"""League Parents, managed through the API as uSync staff do."""

from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.responses import json_object

LEAGUE_PARENTS = "/admin/league-parents"
# What staff have to fill in, and where that League Parent's page is.
SCHOLARS: dict[str, object] = {"name": "Scholars League", "game": "halo", "leagueType": "standard"}
SCHOLARS_PAGE = "/events/leagues/Halo/scholars-league/information"


async def post_league_parent(
    client: httpx.AsyncClient, staff: Account, **fields: object
) -> httpx.Response:
    """::param fields any that differ from SCHOLARS, as the API names them"""

    return await client.post(LEAGUE_PARENTS, json=SCHOLARS | fields, headers=staff.headers)


async def new_league_parent(
    client: httpx.AsyncClient, staff: Account, **fields: object
) -> dict[str, Any]:
    """post_league_parent, for one that's accepted."""

    return json_object(await post_league_parent(client, staff, **fields), 201)


async def edit_league_parent(
    client: httpx.AsyncClient, staff: Account, parent_id: object, **fields: object
) -> httpx.Response:
    return await client.patch(f"{LEAGUE_PARENTS}/{parent_id}", json=fields, headers=staff.headers)


async def delete_league_parent(
    client: httpx.AsyncClient, staff: Account, parent_id: object
) -> httpx.Response:
    return await client.delete(f"{LEAGUE_PARENTS}/{parent_id}", headers=staff.headers)
