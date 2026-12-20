import uuid
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import Select, select, update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.brackets import (
    BracketEvents,
    BracketMatches,
    Brackets,
    EventIssues,
    MatchReports,
)
from tests.support.accounts import Account
from tests.support.hosted_events import Entry, EventWithBracket, HostedEvent, report_score
from tests.support.responses import json_object

# Time moves by backdating: each helper moves the event's timestamps that much further into the
# past, so the sweeper and the rules see them as older.


async def report_conflicting_scores(
    client: httpx.AsyncClient, event: HostedEvent, entries: list[Entry]
) -> str:
    """
    Both sides of r0m0 (live_event's 1st and 4th entries) report that they won, which opens a
    Match Result Dispute. Its Event Issue's id.
    """

    await report_score(client, event, entries[0], 2, 1)
    await report_score(client, event, entries[3], 0, 2)
    [issue] = (await event_issue_queue(client, event, event.host))["open"]
    return str(issue["id"])


async def event_issue_queue(
    client: httpx.AsyncClient, event: EventWithBracket, account: Account
) -> dict[str, Any]:
    return json_object(
        await client.get(f"/brackets/{event.public_id}/issues", headers=account.headers)
    )


async def claim_event_issue(
    client: httpx.AsyncClient, event: EventWithBracket, issue_id: str, account: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/issues/{issue_id}/claim", headers=account.headers
    )


async def dismiss_event_issue(
    client: httpx.AsyncClient, event: EventWithBracket, issue_id: str, account: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/issues/{issue_id}/dismiss", headers=account.headers
    )


async def report_no_show(
    client: httpx.AsyncClient, event: EventWithBracket, match: str, account: Account
) -> httpx.Response:
    """The account's side says the other side of the match didn't show up."""

    return await client.post(
        f"/brackets/{event.public_id}/matches/{match}/no-show", headers=account.headers
    )


async def let_no_shows_be_reported(event: EventWithBracket) -> None:
    """Moves the event's start far enough back, with no wait once a match is ready."""

    await start_an_hour_ago(event)
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketEvents)
            .where(BracketEvents.public_id == event.public_id)
            .values(no_show_minutes=0)
        )


async def start_an_hour_ago(event: EventWithBracket) -> None:
    async with AsyncSessionLocal.begin() as db:
        stored = (
            await db.execute(
                select(BracketEvents).where(BracketEvents.public_id == event.public_id)
            )
        ).scalar_one()
        stored.event.starts_at = clock.now() - timedelta(hours=1)


async def backdate_claims(event: HostedEvent, by: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(EventIssues)
            .where(EventIssues.event_id == event.id)
            .where(EventIssues.claimed_at.is_not(None))
            .values(claimed_at=EventIssues.claimed_at - by)
        )


async def backdate_reports(event: HostedEvent, by: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(MatchReports)
            .where(MatchReports.match_id.in_(_matches_of(event)))
            .values(created_at=MatchReports.created_at - by)
        )


async def backdate_ready_matches(event: HostedEvent, by: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketMatches)
            .where(BracketMatches.id.in_(_matches_of(event)))
            .where(BracketMatches.ready_at.is_not(None))
            .values(ready_at=BracketMatches.ready_at - by)
        )


def _matches_of(event: HostedEvent) -> Select[tuple[uuid.UUID]]:
    return (
        select(BracketMatches.id)
        .join(Brackets, Brackets.id == BracketMatches.bracket_id)
        .where(Brackets.event_id == event.id)
    )
