from dataclasses import dataclass
from typing import Any

import httpx

from tests.support.accounts import Account, create_staff
from tests.support.listed_brackets import create_bracket, create_usync_host, list_entrants
from tests.support.passes import Lan, Pass, add_tier, create_lan

# Staff add, edit, remove, exclude and include the entrants of a listed LAN's bracket (#152).


@dataclass(frozen=True)
class ListedBracket:
    staff: Account
    lan: Lan
    team_pass: Pass
    public_id: str

    @property
    def entrants_url(self) -> str:
        return f"/admin/passes/events/{self.lan.event_id}/bracket/entrants"


async def listed_bracket(client: httpx.AsyncClient) -> ListedBracket:
    """A listed LAN with a 2-player competitor tier, whose bracket staff have created."""

    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan(name="Basai Crown Series")
    team_pass = await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan)
    assert created.status_code == 201, created.text
    return ListedBracket(staff, lan, team_pass, created.json()["public_id"])


async def add_entrant(
    client: httpx.AsyncClient, bracket: ListedBracket, name: str, gamertags: list[str] | None = None
) -> httpx.Response:
    return await client.post(
        bracket.entrants_url,
        json={"name": name, "gamertags": gamertags or []},
        headers=bracket.staff.headers,
    )


async def entrants(client: httpx.AsyncClient, bracket: ListedBracket) -> list[dict[str, Any]]:
    listed = await list_entrants(client, bracket.staff, bracket.lan)
    assert listed.status_code == 200, listed.text
    rows: list[dict[str, Any]] = listed.json()["entrants"]
    return rows


def without_id(entrant: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entrant.items() if key != "id"}


async def test_staff_add_a_team_by_hand(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)

    added = await add_entrant(client, bracket, " Alpha ", [" Ace ", "", "Bolt"])

    assert added.status_code == 201, added.text
    [entrant] = await entrants(client, bracket)
    assert added.json()["entrants"] == [entrant]
    assert without_id(entrant) == {
        "source": "hand_added",
        "pass_order_id": None,
        "name": "Alpha",
        "purchased_name": None,
        "gamertags": ["Ace", "Bolt"],
        "excluded": False,
    }
