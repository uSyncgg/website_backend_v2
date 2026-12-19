from datetime import timedelta
from typing import Any

import httpx

from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import Team, create_team, let_membership_age
from tests.support.notifications import notifications
from tests.support.outside_services import OutsideServices

# Players added together join at the same instant, so each test backdates one: otherwise the
# tie-break could pick the same successor as the rule.


async def test_deleting_the_team_owners_account_passes_the_team_to_a_captain(
    client: httpx.AsyncClient, outside_services: OutsideServices
):
    outside_services.allow("supabase.invalid", FakeSupabase())
    team = await create_team(players=3, captains=2)
    owner, captain, longest_standing = team.players
    await let_membership_age(team, longest_standing, timedelta(days=30))

    deleted = await client.delete("/users/me", headers=owner.headers)

    assert deleted.status_code == 204, deleted.text
    assert (await shown_team(client, team))["owner"]["username"] == captain.username
    assert await notifications(client, captain) == {
        "team_ownership": {"team_id": team.public_id, "team_name": team.name}
    }
    assert await notifications(client, longest_standing) == {}


async def test_without_a_captain_the_team_passes_to_its_longest_standing_member(
    client: httpx.AsyncClient, outside_services: OutsideServices
):
    outside_services.allow("supabase.invalid", FakeSupabase())
    team = await create_team(players=3)
    owner, newer, longest_standing = team.players
    await let_membership_age(team, longest_standing, timedelta(days=1))

    deleted = await client.delete("/users/me", headers=owner.headers)

    assert deleted.status_code == 204, deleted.text
    shown = await shown_team(client, team)
    assert shown["owner"]["username"] == longest_standing.username
    assert {(member["username"], member["role"]) for member in shown["members"]} == {
        (longest_standing.username, "captain"),
        (newer.username, "player"),
    }


async def shown_team(client: httpx.AsyncClient, team: Team) -> dict[str, Any]:
    shown = await client.get(f"/teams/{team.public_id}")
    assert shown.status_code == 200, shown.text
    return dict(shown.json())
