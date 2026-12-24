from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select, update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents, Brackets
from tests.support.accounts import create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.hosted_events import (
    add_entries,
    create_event,
    event_page,
    go_live,
    seed_and_publish,
)
from tests.support.listed_brackets import create_bracket, listed_bracket
from tests.support.notifications import notifications
from tests.support.passes import add_tier
from tests.support.responses import json_object
from tests.support.whole_events import DAY, lan_stage, lan_starting, start_lan

# A host delays the start only before the bracket is Live (#260): once it's underway, a "start
# time moved" notice would mislead everyone entered. A listed LAN's bracket can still be delayed
# then, but only by staff once the LAN itself has started.

STARTS_AT = datetime(2030, 1, 1, 18, tzinfo=UTC)


async def test_delaying_before_live_moves_the_start_and_tells_everyone_entered(
    client: httpx.AsyncClient,
):
    event = await create_event(starts_at=STARTS_AT)
    entries = await add_entries(event, 2)

    response = await client.post(
        f"/brackets/{event.public_id}/delays",
        json={"startsAt": "2030-01-02T18:00:00Z", "reason": "Venue flooded"},
        headers=event.host.headers,
    )

    assert response.status_code == 200, response.text
    assert datetime.fromisoformat((await event_page(client, event))["startsAt"]) == datetime(
        2030, 1, 2, 18, tzinfo=UTC
    )
    for entry in entries:
        for player in entry.team.players:
            assert "event_delayed" in await notifications(client, player)


@pytest.mark.parametrize("stage", ["live", "complete"])
async def test_delaying_once_live_is_refused_and_tells_nobody(
    client: httpx.AsyncClient, stage: str
):
    event = await create_event(starts_at=STARTS_AT)
    entries = await add_entries(event, 2)
    if stage == "live":
        await go_live(event, entries)
    else:
        await complete_event(event, entries)

    response = await client.post(
        f"/brackets/{event.public_id}/delays",
        json={"startsAt": "2030-01-02T18:00:00Z", "reason": "Venue flooded"},
        headers=event.host.headers,
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "The bracket is live, so the start can't be delayed."
    page = await event_page(client, event)
    assert datetime.fromisoformat(page["startsAt"]) == STARTS_AT
    assert page["delays"] == []
    for entry in entries:
        for player in entry.team.players:
            assert "event_delayed" not in await notifications(client, player)


@pytest.mark.parametrize("stage", ["live", "complete"])
async def test_staff_still_delay_a_listed_lan_bracket_once_it_is_live(
    client: httpx.AsyncClient, stage: str
):
    bracket = await listed_bracket(client, "single_elim", 4)
    await seed_and_publish(client, bracket, bracket.seeds, bracket.staff)
    if stage == "complete":
        async with AsyncSessionLocal.begin() as db:
            event = select(BracketEvents.id).where(BracketEvents.public_id == bracket.public_id)
            await db.execute(
                update(Brackets).where(Brackets.event_id.in_(event)).values(status="complete")
            )

    response = await client.post(
        f"/brackets/{bracket.public_id}/delays",
        json={"startsAt": "2030-01-01T19:00:00Z", "reason": "Venue opens late"},
        headers=bracket.staff.headers,
    )

    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["startsAt"]) == datetime(
        2030, 1, 1, 19, tzinfo=UTC
    )


async def test_a_claimed_lans_owner_cant_make_it_upcoming_again_by_delaying_it(
    client: httpx.AsyncClient,
):
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, days=5, owner=owner)
    await add_tier(lan, requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan, starts_at=(clock.now() + DAY).isoformat())
    delays = f"/brackets/{json_object(created, 201)['public_id']}/delays"
    body = {"startsAt": (clock.now() + 2 * DAY).isoformat()}
    await start_lan(lan)

    refused = await client.post(delays, json=body, headers=owner.headers)

    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "This event has started, so only uSync can delay it. Contact uSync support.",
    )
    assert await lan_stage(client, lan) == "underway"

    json_object(await client.post(delays, json=body, headers=staff.headers))

    assert await lan_stage(client, lan) == "upcoming"


async def test_an_event_cant_be_delayed_to_a_date_the_database_cant_hold(
    client: httpx.AsyncClient,
):
    event = await create_event(starts_at=STARTS_AT)

    response = await client.post(
        f"/brackets/{event.public_id}/delays",
        json={"startsAt": "9999-12-31T23:59:59-05:00"},
        headers=event.host.headers,
    )

    assert response.status_code == 422, response.text
