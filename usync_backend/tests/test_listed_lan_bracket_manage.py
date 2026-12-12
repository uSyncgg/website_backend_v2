from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff
from tests.support.hosted_events import add_entry, create_event, create_team
from tests.support.listed_brackets import create_bracket, create_usync_host
from tests.support.passes import Lan, add_tier, create_lan

# uSync staff pass the manager check of a listed LAN's bracket, but only to seed, publish,
# unpublish and rule on it: its other manage endpoints are refused (#148 review).


@dataclass(frozen=True)
class ListedBracket:
    staff: Account
    lan: Lan
    public_id: str

    @property
    def entrants_url(self) -> str:
        return f"/admin/passes/events/{self.lan.event_id}/bracket/entrants"


async def listed_bracket(client: httpx.AsyncClient) -> ListedBracket:
    """A listed LAN with a 2-player competitor tier, whose bracket staff have created."""

    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan(name="Basai Crown Series")
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan, format="double_elim", final_best_of=3)
    assert created.status_code == 201, created.text
    return ListedBracket(staff, lan, created.json()["public_id"])


async def bracket_page(client: httpx.AsyncClient, bracket: ListedBracket) -> dict[str, Any]:
    response = await client.get(f"/brackets/{bracket.public_id}", headers=bracket.staff.headers)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def update(
    client: httpx.AsyncClient, bracket: ListedBracket, body: dict[str, Any]
) -> httpx.Response:
    return await client.patch(
        f"/brackets/{bracket.public_id}", json=body, headers=bracket.staff.headers
    )


async def test_staff_change_best_of_before_publishing(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)

    response = await update(client, bracket, {"bestOf": 5, "finalBestOf": 7})

    assert response.status_code == 200, response.text
    assert (response.json()["bestOf"], response.json()["finalBestOf"]) == (5, 7)


@pytest.mark.parametrize(
    "body",
    [
        {"registrationOpen": True},
        {"entryFeeCents": 500, "prizeFunding": "entry_funded", "payoutStructure": [10000]},
        {"maxEntrants": 8},
        {"minEntrants": 4},
        {"noShowMinutes": 10},
        {"name": "Something else"},
        {"venue": "Elsewhere"},
        {"bestOf": 5, "registrationOpen": True},
    ],
)
async def test_staff_cant_change_sign_ups_money_or_event_details(
    client: httpx.AsyncClient, body: dict[str, Any]
):
    bracket = await listed_bracket(client)
    before = await bracket_page(client, bracket)

    response = await update(client, bracket, body)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "A listed LAN's bracket only lets uSync staff change its best of. Its sign-ups and money "
        "are the listed LAN's passes."
    )
    after = await bracket_page(client, bracket)
    for field in ("registrationOpen", "bestOf", "maxEntrants", "name", "venue", "money"):
        assert after.get(field) == before.get(field)


async def test_staff_cant_remove_an_entrant_through_the_hosted_entrant_list(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    added = await client.post(
        bracket.entrants_url, json={"name": "Alpha", "gamertags": []}, headers=bracket.staff.headers
    )
    assert added.status_code == 201, added.text
    entrant_id = added.json()["entrants"][0]["id"]

    response = await client.delete(
        f"/brackets/{bracket.public_id}/entrants/{entrant_id}", headers=bracket.staff.headers
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "Change a listed LAN bracket's entrants from its staff pass page."
    )
    assert [entrant["name"] for entrant in (await bracket_page(client, bracket))["entrants"]] == [
        "Alpha"
    ]


async def test_staff_can_still_delay_the_start(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)

    response = await client.post(
        f"/brackets/{bracket.public_id}/delays",
        json={"startsAt": "2030-01-01T19:00:00Z", "reason": "Venue opens late"},
        headers=bracket.staff.headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["startsAt"].startswith("2030-01-01T19:00:00")


# ---- a draft's entrants stay with staff --------------------------------------------------


async def add_entrants(client: httpx.AsyncClient, bracket: ListedBracket, *names: str) -> None:
    for name in names:
        added = await client.post(
            bracket.entrants_url,
            json={"name": name, "gamertags": []},
            headers=bracket.staff.headers,
        )
        assert added.status_code == 201, added.text


@pytest.mark.parametrize("who", ["logged_out", "player"])
@pytest.mark.parametrize("seeded", [False, True])
async def test_a_draft_bracket_shows_no_entrants_to_anyone_but_staff(
    client: httpx.AsyncClient, who: str, seeded: bool
):
    bracket = await listed_bracket(client)
    await add_entrants(client, bracket, "Alpha", "Bravo")
    if seeded:
        ids = [entrant["id"] for entrant in (await bracket_page(client, bracket))["entrants"]]
        saved = await client.put(
            f"/brackets/{bracket.public_id}/bracket",
            json={"seeds": ids},
            headers=bracket.staff.headers,
        )
        assert saved.status_code == 200, saved.text
    viewer = await create_account() if who == "player" else None

    response = await client.get(
        f"/brackets/{bracket.public_id}", headers=viewer.headers if viewer else None
    )

    assert response.status_code == 200, response.text
    assert response.json()["entrants"] == []
    assert response.json()["bracket"] is None
    for name in ("Alpha", "Bravo"):
        assert name not in response.text
    staff_view = await bracket_page(client, bracket)
    assert [entrant["name"] for entrant in staff_view["entrants"]] == ["Alpha", "Bravo"]


async def test_a_published_bracket_shows_its_entrants_to_everyone(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await add_entrants(client, bracket, "Alpha", "Bravo")
    ids = [entrant["id"] for entrant in (await bracket_page(client, bracket))["entrants"]]
    url = f"/brackets/{bracket.public_id}/bracket"
    assert (
        await client.put(url, json={"seeds": ids}, headers=bracket.staff.headers)
    ).status_code == 200
    assert (await client.post(f"{url}/publish", headers=bracket.staff.headers)).status_code == 200

    response = await client.get(f"/brackets/{bracket.public_id}")

    assert [entrant["name"] for entrant in response.json()["entrants"]] == ["Alpha", "Bravo"]


async def test_a_hosted_event_still_shows_its_entrants_before_publishing(
    client: httpx.AsyncClient,
):
    event = await create_event()
    entry = await add_entry(event, await create_team())

    response = await client.get(f"/brackets/{event.public_id}")

    assert [entrant["id"] for entrant in response.json()["entrants"]] == [str(entry.id)]
