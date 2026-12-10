from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEntries, BracketEvents, Brackets
from app.models.event_registration import PassPlayer
from tests.support.accounts import Account, create_account, create_staff
from tests.support.fake_stripe import FakeStripe, send_chargeback
from tests.support.hosted_events import add_entry, create_event, create_team
from tests.support.listed_brackets import create_bracket, create_usync_host, list_entrants
from tests.support.passes import (
    Lan,
    Pass,
    add_tier,
    buy_pass,
    create_lan,
    order_up_to_payment,
    order_with_status,
    refund_in_full,
)


@dataclass(frozen=True)
class ListedBracket:
    staff: Account
    lan: Lan
    team_pass: Pass
    public_id: str


async def listed_bracket(client: httpx.AsyncClient) -> ListedBracket:
    """A listed LAN with a 2-player competitor tier, whose bracket staff have created."""

    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan(name="Basai Crown Series")
    team_pass = await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan)
    assert created.status_code == 201, created.text
    return ListedBracket(staff, lan, team_pass, created.json()["public_id"])


def players(*gamertags: str) -> list[PassPlayer]:
    return [{"gamertag": gamertag, "socials": {}} for gamertag in gamertags]


async def test_a_paid_competitor_pass_order_becomes_an_entrant(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    order = await buy_pass(
        client, fake_stripe, bracket.team_pass, team_name="Alpha", players=players("Ace", "Bolt")
    )

    listed = await list_entrants(client, bracket.staff, bracket.lan)

    assert listed.status_code == 200, listed.text
    [entrant] = listed.json()["entrants"]
    assert {key: value for key, value in entrant.items() if key != "id"} == {
        "source": "pass_order",
        "pass_order_id": order.id,
        "name": "Alpha",
        "purchased_name": "Alpha",
        "gamertags": ["Ace", "Bolt"],
        "excluded": False,
    }


async def entrant_names(client: httpx.AsyncClient, bracket: ListedBracket) -> list[str]:
    listed = await list_entrants(client, bracket.staff, bracket.lan)
    assert listed.status_code == 200, listed.text
    return [entrant["name"] for entrant in listed.json()["entrants"]]


@pytest.mark.parametrize("status", ["payment_failed", "expired", "canceled", "refunded"])
async def test_a_pass_order_that_isnt_paid_doesnt_become_an_entrant(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str
):
    bracket = await listed_bracket(client)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Paid")
    await order_with_status(client, fake_stripe, bracket.team_pass, status, team_name="Unpaid")

    assert await entrant_names(client, bracket) == ["Paid"]


async def test_a_held_or_charged_back_pass_order_doesnt_become_an_entrant(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await order_up_to_payment(client, fake_stripe, bracket.team_pass, team_name="Held")
    charged_back = await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Disputed")
    await send_chargeback(client, charged_back.payment_intent)

    assert await entrant_names(client, bracket) == []


async def test_only_orders_on_tiers_that_need_a_team_become_entrants(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    vip_pass = await add_tier(bracket.lan, tier_name="VIP Pass", requires_team=True, team_size=2)
    spectator = await add_tier(bracket.lan, tier_name="Spectator", requires_team=False)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")
    await buy_pass(client, fake_stripe, vip_pass, team_name="Bravo")
    await buy_pass(client, fake_stripe, spectator)

    assert await entrant_names(client, bracket) == ["Alpha", "Bravo"]


async def test_a_new_buyer_shows_up_and_a_refund_removes_the_entrant_at_the_next_load(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    refunded = await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")
    assert await entrant_names(client, bracket) == ["Alpha"]

    await refund_in_full(client, refunded)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Bravo")

    assert await entrant_names(client, bracket) == ["Bravo"]


async def test_reconciling_never_writes_to_a_pass_order(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await buy_pass(
        client, fake_stripe, bracket.team_pass, team_name="  Alpha ", players=players("Ace", "")
    )
    refunded = await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Bravo")
    await list_entrants(client, bracket.staff, bracket.lan)
    await refund_in_full(client, refunded)
    before = await pass_orders(client, bracket)

    await list_entrants(client, bracket.staff, bracket.lan)

    assert await pass_orders(client, bracket) == before


async def pass_orders(client: httpx.AsyncClient, bracket: ListedBracket) -> list[dict[str, Any]]:
    orders: list[dict[str, Any]] = []
    for status in ("paid", "refunded"):
        page = await client.get(
            f"/admin/passes/events/{bracket.lan.event_id}",
            params={"status": status},
            headers=bracket.staff.headers,
        )
        orders += page.json()["pass_orders"]
    return orders


async def test_gamertags_skip_blank_or_missing_ones_from_the_order(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await buy_pass(
        client,
        fake_stripe,
        bracket.team_pass,
        team_name=" Alpha ",
        players=[{"gamertag": " Ace "}, {"gamertag": "  "}, {"socials": {}}],
    )

    [entrant] = (await list_entrants(client, bracket.staff, bracket.lan)).json()["entrants"]

    assert (entrant["name"], entrant["gamertags"]) == ("Alpha", ["Ace"])


async def test_only_usync_staff_can_list_entrants(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    url = f"/admin/passes/events/{bracket.lan.event_id}/bracket/entrants"

    for account in (await create_account(), await create_account("host")):
        assert (await client.get(url, headers=account.headers)).status_code == 403
    assert (await client.get(url)).status_code == 401


async def test_a_listed_lan_without_a_bracket_has_no_entrant_list(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    assert (await list_entrants(client, staff, lan)).status_code == 404


async def seeding_page(
    client: httpx.AsyncClient, public_id: str, account: Account | None
) -> dict[str, Any]:
    """The event as the seeding page loads it, signed in as the account if given."""

    response = await client.get(
        f"/brackets/{public_id}", headers=account.headers if account else None
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def save_draft(
    client: httpx.AsyncClient, public_id: str, account: Account, seeds: list[str]
) -> httpx.Response:
    return await client.put(
        f"/brackets/{public_id}/bracket", json={"seeds": seeds}, headers=account.headers
    )


async def test_staff_save_a_draft_seeding_and_read_it_back(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    for team_name in ("Alpha", "Bravo", "Charlie"):
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team_name)
    page = await seeding_page(client, bracket.public_id, bracket.staff)
    ids = {entrant["name"]: entrant["id"] for entrant in page["entrants"]}
    seeds = [ids["Charlie"], ids["Alpha"], ids["Bravo"]]

    saved = await save_draft(client, bracket.public_id, bracket.staff, seeds)

    assert saved.status_code == 200, saved.text
    reloaded = await seeding_page(client, bracket.public_id, bracket.staff)
    assert reloaded["canManage"] is True
    assert reloaded["bracket"]["status"] == "draft"
    assert reloaded["bracket"]["seeds"] == seeds


async def test_loading_the_seeding_page_as_staff_reconciles_entrants_and_the_draft(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    orders = {
        team_name: await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team_name)
        for team_name in ("Alpha", "Bravo", "Charlie")
    }
    page = await seeding_page(client, bracket.public_id, bracket.staff)
    ids = {entrant["name"]: entrant["id"] for entrant in page["entrants"]}
    await save_draft(client, bracket.public_id, bracket.staff, list(ids.values()))

    await refund_in_full(client, orders["Bravo"])
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Delta")
    reloaded = await seeding_page(client, bracket.public_id, bracket.staff)

    assert [entrant["name"] for entrant in reloaded["entrants"]] == ["Alpha", "Charlie", "Delta"]
    assert reloaded["bracket"]["seeds"] == [ids["Alpha"], ids["Charlie"]]


async def test_only_staff_get_past_the_manager_check_of_a_listed_lan_bracket(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    for team_name in ("Alpha", "Bravo"):
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team_name)
    staff_page = await seeding_page(client, bracket.public_id, bracket.staff)
    seeds = [entrant["id"] for entrant in staff_page["entrants"]]
    player = await create_account()

    refused = await save_draft(client, bracket.public_id, player, seeds)

    assert refused.status_code == 404
    assert (await seeding_page(client, bracket.public_id, player))["canManage"] is False
    assert (await seeding_page(client, bracket.public_id, None))["canManage"] is False


async def test_staff_dont_get_past_the_manager_check_of_a_hosted_event(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    event = await create_event()
    entries = [await add_entry(event, await create_team()) for _ in range(2)]

    refused = await save_draft(client, event.public_id, staff, [str(e.id) for e in entries])

    assert refused.status_code == 404
    page = await seeding_page(client, event.public_id, staff)
    assert page["canManage"] is False


async def test_a_published_bracket_is_no_longer_reconciled(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    orders = [
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team_name)
        for team_name in ("Alpha", "Bravo")
    ]
    page = await seeding_page(client, bracket.public_id, bracket.staff)
    await save_draft(
        client, bracket.public_id, bracket.staff, [entrant["id"] for entrant in page["entrants"]]
    )
    async with AsyncSessionLocal.begin() as db:
        published = select(BracketEvents.id).where(BracketEvents.public_id == bracket.public_id)
        await db.execute(
            update(Brackets).where(Brackets.event_id.in_(published)).values(status="published")
        )

    await refund_in_full(client, orders[0])
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Charlie")

    assert await entrant_names(client, bracket) == ["Alpha", "Bravo"]
    reloaded = await seeding_page(client, bracket.public_id, bracket.staff)
    assert [entrant["name"] for entrant in reloaded["entrants"]] == ["Alpha", "Bravo"]


async def test_a_paid_order_named_like_an_existing_entrant_still_enters_under_a_numbered_name(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    async with AsyncSessionLocal.begin() as db:
        event_id = await db.scalar(
            select(BracketEvents.id).where(BracketEvents.public_id == bracket.public_id)
        )
        # Until staff can add entrants by hand over HTTP (#152).
        db.add(BracketEntries(event_id=event_id, name="ALPHA", source="hand_added"))
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")

    listed = (await list_entrants(client, bracket.staff, bracket.lan)).json()["entrants"]

    assert [(entrant["name"], entrant["purchased_name"]) for entrant in listed] == [
        ("ALPHA", None),
        ("Alpha (2)", "Alpha"),
    ]
