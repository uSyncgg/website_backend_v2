from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import ANY

import httpx
import pytest
from fastapi.exceptions import ResponseValidationError

from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.hosted_events import (
    HostedEvent,
    add_entry,
    cancel_as_staff,
    create_event,
    create_team,
)
from tests.test_bracket_response_contents import add_event_admin, event_page

# The API drops any field its response types leave out, without an error. So these check exactly
# what an event's details and money contain.

FREE: dict[str, Any] = {
    "entryFeeCents": None,
    "prizeFunding": None,
    "guaranteeCents": None,
    "guaranteeFunded": False,
    "hostCutBps": None,
    "payoutStructure": None,
    "platformFeeBps": 500,
    "poolCents": 0,
    "cancelledAt": None,
    "cancelReason": None,
    "payoutDueAt": None,
    "paidOutAt": None,
}
ENTRY_FUNDED = FREE | {
    "entryFeeCents": 1000,
    "prizeFunding": "entry_funded",
    "hostCutBps": 1000,
    "payoutStructure": [7000, 3000],
}

TIERS = [
    {"name": "Player Pass", "price": "5", "capacity": "16"},
    {"name": "Spectator", "price": "2.50", "capacity": ""},
]
PASS_SETUP = {"enabled": True, "notifyEmail": "notify@example.com", "tiers": TIERS}


async def create_entry_funded_event() -> HostedEvent:
    return await create_event(
        team_size=1, entry_fee_cents=1000, host_cut_bps=1000, payout_structure=(7000, 3000)
    )


# ---- details ---------------------------------------------------------------------


async def test_an_event_page_has_the_ruleset_and_sign_up_form_the_host_picked(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    sign_up_form = {
        "playerFields": ["Activision ID"],
        "questions": [
            {"label": "Region", "type": "select", "options": "NA, EU", "required": True},
            {"label": "Notes", "type": "text", "options": "", "required": False},
        ],
    }
    created = await client.post(
        "/brackets",
        json={
            "hostProfile": host.profile_public_id,
            "name": "Hardpoint Night",
            "eventType": "tournament",
            "game": "call_of_duty",
            "gameTitle": "modern_warfare_4",
            "gameMode": "hardpoint",
            "ruleset": "cdl",
            "format": "single_elim",
            "teamSize": "4v4",
            "bestOf": 3,
            "startsAt": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
            "signupForm": sign_up_form,
        },
        headers=host.headers,
    )
    assert created.status_code == 200, created.text

    page = await event_page(client, created.json()["id"])

    assert page["ruleset"] == {
        "key": "cdl",
        "name": "CDL Competitive Settings",
        "url": "https://callofdutyleague.com/en-us/competitive-settings",
    }
    assert page["signupForm"] == sign_up_form


async def test_an_event_with_nothing_set_up_has_empty_details(client: httpx.AsyncClient):
    event = await create_event()

    for viewer in (event.host, None):
        page = await event_page(client, event.public_id, viewer)
        assert page["ruleset"] is None
        assert page["signupForm"] == {"playerFields": [], "questions": []}
        assert page["delays"] == []
        assert page["standings"] == []
    assert (await event_page(client, event.public_id, event.host))["payments"] == {"enabled": False}
    assert (await event_page(client, event.public_id))["payments"] == {
        "enabled": False,
        "tiers": [],
    }


async def test_a_delayed_event_lists_each_delay(client: httpx.AsyncClient):
    first, second, third = (datetime(2030, 1, day, 18, tzinfo=UTC) for day in (1, 2, 3))
    event = await create_event(starts_at=first)
    for starts_at, reason in ((second, "Venue flooded"), (third, "")):
        delayed = await client.post(
            f"/brackets/{event.public_id}/delays",
            json={"startsAt": starts_at.isoformat(), "reason": reason},
            headers=event.host.headers,
        )
        assert delayed.status_code == 200, delayed.text

    delays = (await event_page(client, event.public_id))["delays"]

    assert [
        {
            "from": datetime.fromisoformat(delay["from"]),
            "to": datetime.fromisoformat(delay["to"]),
            **{key: value for key, value in delay.items() if key not in ("from", "to")},
        }
        for delay in delays
    ] == [
        {"from": first, "to": second, "reason": "Venue flooded", "at": ANY},
        {"from": second, "to": third, "reason": "", "at": ANY},
    ]
    assert all(datetime.fromisoformat(delay["at"]) for delay in delays)


# ---- pass setup ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "public"),
    [
        pytest.param(PASS_SETUP, {"enabled": True, "tiers": TIERS}, id="passes"),
        pytest.param(
            PASS_SETUP | {"tiers": [{"name": "Player Pass"}]},
            {"enabled": True, "tiers": [{"name": "Player Pass", "price": None, "capacity": None}]},
            id="tier with only a name",
        ),
        pytest.param(PASS_SETUP | {"tiers": []}, {"enabled": True, "tiers": []}, id="no tiers"),
        pytest.param(
            {"enabled": False, "notifyEmail": "notify@example.com"},
            {"enabled": False, "tiers": []},
            id="passes off",
        ),
    ],
)
async def test_the_notification_email_reaches_only_the_host_and_event_admins(
    client: httpx.AsyncClient, stored: dict[str, Any], public: dict[str, Any]
):
    event = await create_event(payments=stored)
    admin = await add_event_admin(client, event)
    entrant = (await add_entry(event, await create_team(2))).team.captain

    async def payments_seen_by(account: Account | None) -> Any:
        return (await event_page(client, event.public_id, account))["payments"]

    for manager in (event.host, admin):
        assert await payments_seen_by(manager) == stored
    for visitor in (None, await create_account(), entrant):
        assert await payments_seen_by(visitor) == public


async def test_a_badly_stored_pass_setup_fails_instead_of_hiding_the_hosts_notification_email(
    client: httpx.AsyncClient,
):
    # It fits only the public view, which has no notification email.
    tier = {"name": "Player Pass", "price": None, "capacity": None}
    event = await create_event(payments=PASS_SETUP | {"tiers": [tier]})

    with pytest.raises(ResponseValidationError):
        await event_page(client, event.public_id, event.host)


# ---- money -----------------------------------------------------------------------


async def test_a_free_events_money_is_empty(client: httpx.AsyncClient):
    event = await create_event()

    assert (await event_page(client, event.public_id))["money"] == FREE


async def test_an_event_with_an_entry_fee_shows_its_money_settings_and_pool(
    client: httpx.AsyncClient,
):
    event = await create_entry_funded_event()
    await add_entry(event, await create_team(1))

    page = await event_page(client, event.public_id)

    assert page["money"] == ENTRY_FUNDED | {"poolCents": 1000}


async def test_a_guaranteed_event_shows_its_funded_guarantee(client: httpx.AsyncClient):
    event = await create_event(guarantee_cents=20_000)

    page = await event_page(client, event.public_id)

    assert page["money"] == FREE | {
        "prizeFunding": "guaranteed",
        "guaranteeCents": 20_000,
        "guaranteeFunded": True,
        "payoutStructure": [10_000],
    }


async def test_a_paid_out_event_has_its_placements_and_prizes(client: httpx.AsyncClient):
    event = await create_entry_funded_event()
    winner, runner_up = [await add_entry(event, await create_team(1)) for _ in range(2)]
    await complete_event(event, [winner, runner_up])

    async def standings_and_money() -> tuple[Any, Any]:
        page = await event_page(client, event.public_id)
        return page["standings"], page["money"]

    def placed(prizes: tuple[int | None, int | None]) -> list[dict[str, Any]]:
        return [
            {"entrantId": str(entry.id), "placement": placement, "prizeCents": prize}
            for placement, (entry, prize) in enumerate(
                zip((winner, runner_up), prizes, strict=True), start=1
            )
        ]

    standings, money = await standings_and_money()
    assert standings == placed((None, None))
    assert money == ENTRY_FUNDED | {"poolCents": 2000, "payoutDueAt": ANY}
    assert datetime.fromisoformat(money["payoutDueAt"])

    await sweep_once()

    standings, money = await standings_and_money()
    # Of the 2000 pool, uSync takes 100 and the host 190.
    assert standings == placed((1197, 513))
    assert money == ENTRY_FUNDED | {"payoutDueAt": ANY, "paidOutAt": ANY}
    assert datetime.fromisoformat(money["paidOutAt"])


async def test_staff_cancelling_an_event_get_when_it_was_cancelled(client: httpx.AsyncClient):
    event = await create_entry_funded_event()
    await add_entry(event, await create_team(1))

    cancelled = await cancel_as_staff(client, event, await create_staff())

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json() == {"id": event.public_id, "cancelledAt": ANY}
    cancelled_at = cancelled.json()["cancelledAt"]
    assert datetime.fromisoformat(cancelled_at)
    page = await event_page(client, event.public_id)
    assert page["money"] == ENTRY_FUNDED | {"cancelledAt": cancelled_at, "cancelReason": "admin"}


# ---- the API schema --------------------------------------------------------------


async def test_the_api_schema_describes_an_events_details_and_money(client: httpx.AsyncClient):
    api = (await client.get("/openapi.json")).json()
    event = api["components"]["schemas"]["EventOut"]["properties"]

    def ref(name: str) -> dict[str, str]:
        return {"$ref": f"#/components/schemas/{name}"}

    assert event["ruleset"]["anyOf"] == [ref("RulesetView"), {"type": "null"}]
    assert event["payments"]["anyOf"] == [ref("PaymentsData"), ref("PublicPaymentsView")]
    assert event["signupForm"] == ref("SignupFormData")
    assert event["delays"]["items"] == ref("EventDelayData")
    assert event["money"] == ref("EventMoney")
    assert event["standings"]["items"] == ref("StandingView")
    cancel = api["paths"]["/admin/events/{event_id}/cancel"]["post"]["responses"]["200"]
    assert cancel["content"]["application/json"]["schema"] == ref("CancelledEvent")
