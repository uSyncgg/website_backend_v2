import uuid
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents
from app.models.wallet import LedgerAccounts
from tests.support.accounts import create_account, create_staff
from tests.support.event_records import stored_event
from tests.support.listed_brackets import create_bracket
from tests.support.passes import Lan, add_tier, create_lan


async def test_staff_create_a_bracket_for_a_listed_lan_and_the_pass_page_links_it(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(name="Basai Crown Series")
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=4)

    created = await create_bracket(client, staff, lan)

    assert created.status_code == 201, created.text
    bracket = created.json()
    assert bracket["status"] == "draft"
    assert bracket["public_id"].startswith("evt-")
    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    assert page.json()["bracket"] == bracket


async def test_pass_page_has_no_bracket_until_staff_create_one(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)

    assert page.json()["bracket"] is None


async def test_the_bracket_takes_staff_settings_and_copies_the_listed_lan(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    host = await create_account("host")
    lan = await create_lan(
        name="Basai Crown Series",
        game="Call of Duty",
        first_day=date(2026, 12, 12),
        last_day=date(2026, 12, 13),
        host=host,
    )
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=4)
    await add_tier(lan, tier_name="VIP Pass", requires_team=True, team_size=4)
    await add_tier(lan, tier_name="Spectator", requires_team=False)

    created = await create_bracket(
        client,
        staff,
        lan,
        format="double_elim",
        best_of=3,
        final_best_of=5,
        starts_at="2026-12-12T17:00:00Z",
    )

    event = (await client.get(f"/brackets/{created.json()['public_id']}")).json()
    assert {
        key: event[key]
        for key in (
            "name",
            "eventType",
            "gameKey",
            "format",
            "teamSize",
            "bestOf",
            "finalBestOf",
            "startsAt",
            "locationType",
            "venue",
            "registrationOpen",
            "hostProfile",
            "entrants",
            "bracket",
        )
    } == {
        "name": "Basai Crown Series",
        "eventType": "lan",
        "gameKey": "call_of_duty",
        "format": "double_elim",
        "teamSize": "4v4",
        "bestOf": 3,
        "finalBestOf": 5,
        "startsAt": "2026-12-12T17:00:00+00:00",
        "locationType": "in_person",
        "venue": "Testville",
        "registrationOpen": False,
        "hostProfile": host.profile_public_id,
        "entrants": [],
        "bracket": None,
    }


async def test_a_call_of_duty_bracket_plays_modern_warfare_4_under_cdl_competitive_settings(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(name="Basai Crown Series", game="Call of Duty")
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan)

    event = (await client.get(f"/brackets/{created.json()['public_id']}")).json()
    assert (event["gameTitleKey"], event["gameTitle"]) == ("modern_warfare_4", "Modern Warfare 4")
    assert event["ruleset"] == {
        "key": "cdl",
        "name": "CDL Competitive Settings",
        "url": "https://callofdutyleague.com/en-us/competitive-settings",
    }


async def test_a_bracket_for_another_game_has_no_title_or_ruleset(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(game="Halo")
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan)

    assert created.status_code == 201, created.text
    event = (await client.get(f"/brackets/{created.json()['public_id']}")).json()
    assert (event["gameTitleKey"], event["ruleset"]) == (None, None)


async def test_finals_best_of_is_dropped_for_formats_without_a_final(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan, format="round_robin", final_best_of=5)

    event = (await client.get(f"/brackets/{created.json()['public_id']}")).json()
    assert event["finalBestOf"] is None


async def test_the_bracket_is_free_with_no_event_pool_or_payout(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan)

    event = (await client.get(f"/brackets/{created.json()['public_id']}")).json()
    assert {
        key: event["money"][key]
        for key in (
            "entryFeeCents",
            "prizeFunding",
            "guaranteeCents",
            "hostCutBps",
            "payoutStructure",
            "poolCents",
            "payoutDueAt",
        )
    } == {
        "entryFeeCents": None,
        "prizeFunding": None,
        "guaranteeCents": None,
        "hostCutBps": None,
        "payoutStructure": None,
        "poolCents": 0,
        "payoutDueAt": None,
    }
    async with AsyncSessionLocal() as db:
        ledger_accounts = (
            await db.execute(
                select(LedgerAccounts)
                .join(BracketEvents, BracketEvents.id == LedgerAccounts.event_id)
                .where(BracketEvents.public_id == event["id"])
            )
        ).all()
    assert ledger_accounts == []


async def test_a_listed_lan_gets_only_one_bracket(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)
    first = await create_bracket(client, staff, lan)

    second = await create_bracket(client, staff, lan, format="swiss")

    assert second.status_code == 409
    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    assert page.json()["bracket"] == first.json()


async def test_only_usync_staff_can_create_a_bracket(client: httpx.AsyncClient):
    player = await create_account()
    host = await create_account("host")
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    for account in (player, host):
        assert (await create_bracket(client, account, lan)).status_code == 403
    logged_out = await client.post(
        f"/admin/passes/events/{lan.event_id}/bracket",
        json={"format": "single_elim", "best_of": 3, "starts_at": "2030-01-01T18:00:00Z"},
    )

    assert logged_out.status_code == 401
    staff = await create_staff(can_manage_money=False)
    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    assert page.json()["bracket"] is None


async def test_a_listed_lan_without_a_tier_that_needs_a_team_cant_have_a_bracket(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=False)

    created = await create_bracket(client, staff, lan)

    assert created.status_code == 409


async def test_competitor_tiers_with_different_team_sizes_cant_have_a_bracket(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, tier_name="Duos", requires_team=True, team_size=2)
    await add_tier(lan, tier_name="Squads", requires_team=True, team_size=4)

    created = await create_bracket(client, staff, lan)

    assert created.status_code == 409


async def test_a_listed_lan_whose_game_usync_doesnt_support_cant_have_a_bracket(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(game="Conventions")
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan)

    assert created.status_code == 409


async def test_an_unknown_listed_lan_or_one_without_pass_tiers_cant_have_a_bracket(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    passless = await create_lan()
    unknown = Lan(event_id=uuid.uuid4(), slug="unknown")

    for lan in (passless, unknown):
        assert (await create_bracket(client, staff, lan)).status_code == 404


async def test_a_listed_lan_without_a_host_can_have_a_bracket(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan)

    assert created.status_code == 201, created.text
    public_id = created.json()["public_id"]
    page = await client.get(f"/brackets/{public_id}", headers=staff.headers)
    assert page.status_code == 200, page.text
    assert (page.json()["host"], page.json()["hostProfile"]) == (None, None)
    assert (page.json()["canManage"], page.json()["isEventOwner"]) == (True, False)
    assert (await stored_event(public_id)).id == lan.event_id


@pytest.mark.parametrize(
    "settings",
    [
        {"format": "no_such_format"},
        {"best_of": 2},
        {"final_best_of": 4},
        {"starts_at": "2030-01-01T18:00:00"},
    ],
)
async def test_bad_settings_are_rejected(client: httpx.AsyncClient, settings: dict[str, Any]):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, requires_team=True)

    created = await create_bracket(client, staff, lan, **settings)

    assert created.status_code == 422


async def test_the_bracket_is_hidden_from_game_pages_and_profile_listings(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    host = await create_account("host")
    lan = await create_lan(game="Halo", host=host)
    await add_tier(lan, requires_team=True)
    created = await create_bracket(client, staff, lan, starts_at="2030-01-01T18:00:00Z")
    public_id = created.json()["public_id"]

    game_page = await client.get("/brackets/discover", params={"game": "halo", "type": "lan"})
    profile_listing = await client.get(f"/brackets/profile/{host.profile_public_id}")

    assert game_page.status_code == 200
    assert game_page.json()["events"] == []
    assert profile_listing.status_code == 200
    assert profile_listing.json()["events"] == []
    assert (await client.get(f"/brackets/{public_id}")).status_code == 200
