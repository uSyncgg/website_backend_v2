import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Select, select, update

from app.core.db import AsyncSessionLocal
from app.models.brackets import (
    BracketEvents,
    BracketMatches,
    Brackets,
    EventIssues,
    MatchReports,
)
from tests.support.accounts import Account
from tests.support.hosted_events import Entry, HostedEvent, report_score

# Time moves by backdating: each helper moves the event's timestamps that much further into the
# past, so the sweeper and the rules see them as older.


async def dispute(client: httpx.AsyncClient, event: HostedEvent, entries: list[Entry]) -> str:
    """Both sides of r0m0 (live_event's 1st and 4th entries) say they won. The dispute's id."""

    await report_score(client, event, entries[0], 2, 1)
    await report_score(client, event, entries[3], 0, 2)
    [issue] = (await event_issue_queue(client, event, event.host))["open"]
    return str(issue["id"])


async def event_issue_queue(
    client: httpx.AsyncClient, event: HostedEvent, account: Account
) -> dict[str, Any]:
    queue = await client.get(f"/brackets/{event.public_id}/issues", headers=account.headers)
    assert queue.status_code == 200, queue.text
    return dict(queue.json())


async def claim_event_issue(
    client: httpx.AsyncClient, event: HostedEvent, issue_id: str, account: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/issues/{issue_id}/claim", headers=account.headers
    )


async def let_no_shows_be_reported(event: HostedEvent) -> None:
    """Moves the event's start far enough back, with no wait once a match is ready."""

    await start_an_hour_ago(event)
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketEvents).where(BracketEvents.id == event.id).values(no_show_minutes=0)
        )


async def start_an_hour_ago(event: HostedEvent) -> None:
    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(BracketEvents, event.id)).event.starts_at = datetime.now(UTC) - timedelta(
            hours=1
        )


async def let_claims_age(event: HostedEvent, time: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(EventIssues)
            .where(EventIssues.event_id == event.id)
            .where(EventIssues.claimed_at.is_not(None))
            .values(claimed_at=EventIssues.claimed_at - time)
        )


async def let_reports_age(event: HostedEvent, time: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(MatchReports)
            .where(MatchReports.match_id.in_(_matches_of(event)))
            .values(created_at=MatchReports.created_at - time)
        )


async def let_ready_matches_wait(event: HostedEvent, time: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketMatches)
            .where(BracketMatches.id.in_(_matches_of(event)))
            .where(BracketMatches.ready_at.is_not(None))
            .values(ready_at=BracketMatches.ready_at - time)
        )


def _matches_of(event: HostedEvent) -> Select[tuple[uuid.UUID]]:
    return (
        select(BracketMatches.id)
        .join(Brackets, Brackets.id == BracketMatches.bracket_id)
        .where(Brackets.event_id == event.id)
    )
