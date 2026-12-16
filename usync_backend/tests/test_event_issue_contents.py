from datetime import UTC, datetime, timedelta
from unittest.mock import ANY

import httpx
from sqlalchemy import update

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents
from app.models.host_data import Events
from tests.support.event_records import stored_event
from tests.support.hosted_events import HostedEvent, live_event, report_score

# The API drops any field its response types leave out, without an error. So these check exactly
# what the Event Issue Queue contains.


async def test_a_disputed_score_shows_the_host_both_reports_open_and_closed(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    first, second = entries[0], entries[3]
    await report_score(client, event, first, 2, 1)
    await report_score(client, event, second, 0, 2)
    url = f"/brackets/{event.public_id}/issues"

    queue = await client.get(url, headers=event.host.headers)

    assert queue.status_code == 200, queue.text
    dispute = {
        "id": ANY,
        "type": "dispute",
        "label": "Disputed score",
        "status": "open",
        "matchId": "r0m0",
        "raisedBy": None,
        "data": {
            "summary": f"{first.team.name} vs {second.team.name}: each side says it won.",
            "reports": {
                str(first.id): {"scoreA": 2, "scoreB": 1},
                str(second.id): {"scoreA": 0, "scoreB": 2},
            },
        },
        "createdAt": ANY,
        "claimedBy": None,
        "claimedAt": None,
        "closedBy": None,
        "closedAt": None,
    }
    assert queue.json() == {"open": [dispute], "closed": []}

    issue_id = queue.json()["open"][0]["id"]
    dismissed = await client.post(f"{url}/{issue_id}/dismiss", headers=event.host.headers)

    assert dismissed.status_code == 200, dismissed.text
    closed = {"status": "dismissed", "closedBy": event.host.username, "closedAt": ANY}
    assert dismissed.json() == {"open": [], "closed": [dispute | closed]}


async def test_a_no_show_names_the_entrant_it_is_against(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    first, second = entries[0], entries[3]
    await let_no_shows_be_reported(event)
    reported = await client.post(
        f"/brackets/{event.public_id}/matches/r0m0/no-show", headers=first.team.captain.headers
    )
    assert reported.status_code == 200, reported.text

    queue = await client.get(f"/brackets/{event.public_id}/issues", headers=event.host.headers)

    assert queue.status_code == 200, queue.text
    [issue] = queue.json()["open"]
    assert (issue["type"], issue["raisedBy"]) == ("no_show", first.team.name)
    assert issue["data"] == {
        "summary": f"{first.team.name} says {second.team.name} didn't show up.",
        "against": str(second.id),
    }


async def test_the_api_schema_describes_an_event_issues_data(client: httpx.AsyncClient):
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

    data = schemas["IssueOut"]["properties"]["data"]
    assert data == {"$ref": "#/components/schemas/IssueData"}
    assert set(schemas["IssueData"]["properties"]) == {"summary", "reports", "against"}
    assert "required" not in schemas["IssueData"]


async def let_no_shows_be_reported(event: HostedEvent) -> None:
    """Moves the event's start far enough back, with no wait once a match is ready."""

    event_id = (await stored_event(event.public_id)).id
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Events)
            .where(Events.id == event_id)
            .values(starts_at=datetime.now(UTC) - timedelta(hours=1))
        )
        await db.execute(
            update(BracketEvents).where(BracketEvents.id == event.id).values(no_show_minutes=0)
        )
