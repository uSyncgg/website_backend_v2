from datetime import UTC, datetime

import httpx
import pytest

from tests.support.completed_events import complete_event
from tests.support.hosted_events import add_entries, create_event, event_page, go_live
from tests.support.notifications import notifications

# A host delays the start only before the bracket is Live (#260): once it's underway, a "start
# time moved" notice would mislead everyone entered.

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
