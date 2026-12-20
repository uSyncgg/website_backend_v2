from datetime import timedelta
from typing import Any

import httpx

from tests.support.accounts import delete_own_account
from tests.support.hosted_events import Team, backdate_membership, create_team
from tests.support.notifications import notifications
from tests.support.outside_services import OutsideServices
from tests.support.responses import json_object

# Players added together join at the same instant, so each test backdates one: otherwise the
# tie-break could pick the same successor as the rule.


async def test_deleting_the_team_owners_account_passes_the_team_to_a_captain(
    client: httpx.AsyncClient, outside_services: OutsideServices
):
    team = await create_team(players=3, captains=2)
    owner, captain, longest_standing = team.players
    await backdate_membership(team, longest_standing, by=timedelta(days=30))

    await delete_own_account(client, outside_services, owner)

    assert (await shown_team(client, team))["owner"]["username"] == captain.username
    assert await notifications(client, captain) == {
        "team_ownership": {"team_id": team.public_id, "team_name": team.name}
    }
    assert await notifications(client, longest_standing) == {}


async def test_without_a_captain_the_team_passes_to_its_longest_standing_member(
    client: httpx.AsyncClient, outside_services: OutsideServices
):
    team = await create_team(players=3)
    owner, newer, longest_standing = team.players
    await backdate_membership(team, longest_standing, by=timedelta(days=1))

    await delete_own_account(client, outside_services, owner)

    shown = await shown_team(client, team)
    assert shown["owner"]["username"] == longest_standing.username
    assert {(member["username"], member["role"]) for member in shown["members"]} == {
        (longest_standing.username, "captain"),
        (newer.username, "player"),
    }


async def shown_team(client: httpx.AsyncClient, team: Team) -> dict[str, Any]:
    return json_object(await client.get(f"/teams/{team.public_id}"))
