import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents, Brackets
from tests.support.accounts import Account, create_account, create_staff
from tests.support.fake_stripe import FakeStripe
from tests.support.listed_brackets import create_bracket, create_usync_host, list_entrants
from tests.support.passes import Lan, Pass, add_tier, buy_pass, create_lan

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


async def change_entrant(
    client: httpx.AsyncClient, bracket: ListedBracket, entrant_id: str, **change: Any
) -> httpx.Response:
    return await client.patch(
        f"{bracket.entrants_url}/{entrant_id}", json=change, headers=bracket.staff.headers
    )


async def remove_entrant(
    client: httpx.AsyncClient, bracket: ListedBracket, entrant_id: str
) -> httpx.Response:
    return await client.delete(
        f"{bracket.entrants_url}/{entrant_id}", headers=bracket.staff.headers
    )


async def entrant_ids(client: httpx.AsyncClient, bracket: ListedBracket) -> dict[str, str]:
    return {entrant["name"]: entrant["id"] for entrant in await entrants(client, bracket)}


async def seeding_page(client: httpx.AsyncClient, bracket: ListedBracket) -> dict[str, Any]:
    """The event as staff load it on the seeding page."""

    response = await client.get(f"/brackets/{bracket.public_id}", headers=bracket.staff.headers)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def save_draft(
    client: httpx.AsyncClient, bracket: ListedBracket, seeds: list[str]
) -> httpx.Response:
    return await client.put(
        f"/brackets/{bracket.public_id}/bracket",
        json={"seeds": seeds},
        headers=bracket.staff.headers,
    )


async def test_an_excluded_entrant_drops_out_of_seeding_and_comes_back_when_included(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    for team_name in ("Alpha", "Bravo", "Charlie"):
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team_name)
    ids = await entrant_ids(client, bracket)
    assert (await save_draft(client, bracket, list(ids.values()))).status_code == 200

    excluded = await change_entrant(client, bracket, ids["Bravo"], excluded=True)

    assert excluded.status_code == 200, excluded.text
    page = await seeding_page(client, bracket)
    assert [entrant["name"] for entrant in page["entrants"]] == ["Alpha", "Charlie"]
    assert page["bracket"]["seeds"] == [ids["Alpha"], ids["Charlie"]]
    refused = await save_draft(client, bracket, list(ids.values()))
    assert refused.status_code == 422

    included = await change_entrant(client, bracket, ids["Bravo"], excluded=False)

    assert included.status_code == 200, included.text
    page = await seeding_page(client, bracket)
    assert [entrant["name"] for entrant in page["entrants"]] == ["Alpha", "Bravo", "Charlie"]
    assert (await save_draft(client, bracket, list(ids.values()))).status_code == 200


async def test_editing_a_pass_order_entrant_leaves_the_pass_order_as_bought(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    order = await buy_pass(
        client,
        fake_stripe,
        bracket.team_pass,
        team_name="Alpha",
        players=[{"gamertag": "Ace", "socials": {}}, {"gamertag": "Bolt", "socials": {}}],
    )
    [entrant] = await entrants(client, bracket)
    before = await paid_orders(client, bracket)

    edited = await change_entrant(
        client, bracket, entrant["id"], name=" Alpha Esports ", gamertags=["Ace", "Sub"]
    )

    assert edited.status_code == 200, edited.text
    assert [without_id(e) for e in edited.json()["entrants"]] == [
        {
            "source": "pass_order",
            "pass_order_id": order.id,
            "name": "Alpha Esports",
            "purchased_name": "Alpha",
            "gamertags": ["Ace", "Sub"],
            "excluded": False,
        }
    ]
    assert await paid_orders(client, bracket) == before


async def paid_orders(client: httpx.AsyncClient, bracket: ListedBracket) -> list[dict[str, Any]]:
    page = await client.get(
        f"/admin/passes/events/{bracket.lan.event_id}",
        params={"status": "paid"},
        headers=bracket.staff.headers,
    )
    orders: list[dict[str, Any]] = page.json()["pass_orders"]
    return orders


async def test_staff_edit_and_remove_a_hand_added_team(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await add_entrant(client, bracket, "Alpha", ["Ace"])
    await add_entrant(client, bracket, "Bravo")
    ids = await entrant_ids(client, bracket)

    edited = await change_entrant(client, bracket, ids["Alpha"], gamertags=["Ace", "Bolt"])
    assert edited.status_code == 200, edited.text
    removed = await remove_entrant(client, bracket, ids["Bravo"])

    assert removed.status_code == 200, removed.text
    assert [(e["name"], e["gamertags"]) for e in await entrants(client, bracket)] == [
        ("Alpha", ["Ace", "Bolt"])
    ]
    page = await seeding_page(client, bracket)
    assert [entrant["name"] for entrant in page["entrants"]] == ["Alpha"]


async def test_a_pass_order_entrant_cant_be_removed_and_a_hand_added_one_cant_be_excluded(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")
    await add_entrant(client, bracket, "Bravo")
    ids = await entrant_ids(client, bracket)

    assert (await remove_entrant(client, bracket, ids["Alpha"])).status_code == 409
    assert (await change_entrant(client, bracket, ids["Bravo"], excluded=True)).status_code == 409
    assert [(e["name"], e["excluded"]) for e in await entrants(client, bracket)] == [
        ("Alpha", False),
        ("Bravo", False),
    ]


async def test_names_already_taken_ignoring_case_are_rejected_on_add_and_edit(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Charlie")
    await add_entrant(client, bracket, "Bravo")
    ids = await entrant_ids(client, bracket)
    await change_entrant(client, bracket, ids["Charlie"], excluded=True)

    assert (await add_entrant(client, bracket, " ALPHA ")).status_code == 409
    assert (await add_entrant(client, bracket, "charlie")).status_code == 409
    assert (await change_entrant(client, bracket, ids["Bravo"], name="alpha")).status_code == 409
    assert (await change_entrant(client, bracket, ids["Alpha"], name="BRAVO")).status_code == 409
    recased = await change_entrant(client, bracket, ids["Alpha"], name="ALPHA")
    assert recased.status_code == 200, recased.text
    assert [e["name"] for e in await entrants(client, bracket)] == ["ALPHA", "Charlie", "Bravo"]


async def test_a_team_has_a_name_and_at_most_the_team_size_of_gamertags(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    await add_entrant(client, bracket, "Alpha")
    ids = await entrant_ids(client, bracket)

    assert (await add_entrant(client, bracket, "Bravo", ["A", "B", "C"])).status_code == 422
    assert (await add_entrant(client, bracket, "   ")).status_code == 422
    too_many = await change_entrant(client, bracket, ids["Alpha"], gamertags=["A", "B", "C"])
    assert too_many.status_code == 422
    assert (await change_entrant(client, bracket, ids["Alpha"], name="")).status_code == 422
    assert [(e["name"], e["gamertags"]) for e in await entrants(client, bracket)] == [("Alpha", [])]


async def test_edits_and_exclusions_survive_reconciling(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Bravo")
    ids = await entrant_ids(client, bracket)
    await change_entrant(client, bracket, ids["Alpha"], name="Alpha Esports", gamertags=["Sub"])
    await change_entrant(client, bracket, ids["Bravo"], excluded=True)

    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Charlie")
    await seeding_page(client, bracket)

    assert [
        (e["name"], e["gamertags"], e["excluded"]) for e in await entrants(client, bracket)
    ] == [
        ("Alpha Esports", ["Sub"], False),
        ("Bravo", ["Buyer"], True),
        ("Charlie", ["Buyer"], False),
    ]


async def test_a_paid_order_named_like_a_hand_added_team_is_flagged_as_a_possible_duplicate(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await add_entrant(client, bracket, "ALPHA")
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")

    listed = await list_entrants(client, bracket.staff, bracket.lan)

    ids = {entrant["name"]: entrant["id"] for entrant in listed.json()["entrants"]}
    assert list(ids) == ["ALPHA", "Alpha (2)"]
    assert listed.json()["possible_duplicates"] == [
        {"entrant_id": ids["Alpha (2)"], "duplicate_of": "ALPHA"}
    ]

    resolved = await change_entrant(client, bracket, ids["Alpha (2)"], excluded=True)

    assert resolved.json()["possible_duplicates"] == []


async def test_every_entrant_change_is_rejected_once_the_bracket_is_published(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")
    await add_entrant(client, bracket, "Bravo")
    ids = await entrant_ids(client, bracket)
    await save_draft(client, bracket, list(ids.values()))
    await mark_published(bracket)

    assert (await add_entrant(client, bracket, "Charlie")).status_code == 409
    assert (await change_entrant(client, bracket, ids["Alpha"], name="Delta")).status_code == 409
    assert (await change_entrant(client, bracket, ids["Alpha"], excluded=True)).status_code == 409
    assert (await remove_entrant(client, bracket, ids["Bravo"])).status_code == 409
    assert [(e["name"], e["excluded"]) for e in await entrants(client, bracket)] == [
        ("Alpha", False),
        ("Bravo", False),
    ]


async def mark_published(bracket: ListedBracket) -> None:
    """Publishes the saved draft directly; publishing over HTTP is #153's."""

    async with AsyncSessionLocal.begin() as db:
        event = select(BracketEvents.id).where(BracketEvents.public_id == bracket.public_id)
        await db.execute(
            update(Brackets).where(Brackets.event_id.in_(event)).values(status="published")
        )


async def test_an_unknown_entrant_or_one_of_another_bracket_is_not_found(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    other_lan = await create_lan(name="Other LAN")
    await add_tier(other_lan, requires_team=True, team_size=2)
    await create_bracket(client, bracket.staff, other_lan)
    other = ListedBracket(bracket.staff, other_lan, bracket.team_pass, "")
    await add_entrant(client, other, "Alpha")
    [foreign] = await entrants(client, other)

    assert (await change_entrant(client, bracket, foreign["id"], name="X")).status_code == 404
    assert (await remove_entrant(client, bracket, foreign["id"])).status_code == 404
    assert (await remove_entrant(client, bracket, str(uuid.uuid4()))).status_code == 404


async def test_only_usync_staff_can_change_entrants(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await add_entrant(client, bracket, "Alpha")
    [entrant] = await entrants(client, bracket)
    url = f"{bracket.entrants_url}/{entrant['id']}"

    for account in (await create_account(), await create_account("host"), None):
        headers = account.headers if account else None
        expected = 403 if account else 401
        added = await client.post(
            bracket.entrants_url, json={"name": "Bravo", "gamertags": []}, headers=headers
        )
        assert added.status_code == expected
        changed = await client.patch(url, json={"name": "Bravo"}, headers=headers)
        assert changed.status_code == expected
        assert (await client.delete(url, headers=headers)).status_code == expected
    assert [e["name"] for e in await entrants(client, bracket)] == ["Alpha"]
