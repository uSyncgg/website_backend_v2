import uuid
from datetime import timedelta

from sqlalchemy import delete, select, update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.brackets import (
    BracketEvents,
    BracketMatches,
    Brackets,
    EventIssues,
    EventStandings,
)
from app.models.users import Profiles
from tests.support.accounts import Account
from tests.support.hosted_events import Entry, HostedEvent, go_live

PAYOUT_WAIT = timedelta(hours=24)


async def complete_event(
    event: HostedEvent,
    entries: list[Entry],
    *,
    placements: list[int] | None = None,
    standings_age: timedelta = PAYOUT_WAIT,
) -> None:
    """
    Completes the event with its entries placed 1st, 2nd, 3rd... in the order given, unless
    `placements` says otherwise. By default, the standings are just old enough for payout. It has no
    matches.
    """

    await go_live(event, entries)
    completed_at = clock.now() - standings_age
    async with AsyncSessionLocal.begin() as db:
        bracket = (
            await db.execute(select(Brackets).where(Brackets.event_id == event.id))
        ).scalar_one()
        bracket.status, bracket.completed_at = "complete", completed_at
        await db.execute(
            update(BracketEvents)
            .where(BracketEvents.id == event.id)
            .values(registration_open=False, payout_due_at=completed_at + PAYOUT_WAIT)
        )
        db.add_all(
            EventStandings(
                event_id=event.id, entry_id=entry.id, placement=placement, recorded_at=completed_at
            )
            for entry, placement in zip(
                entries, placements or range(1, len(entries) + 1), strict=True
            )
        )


async def add_final(event: HostedEvent, winner: Entry, runner_up: Entry) -> None:
    """Gives a completed event its final, won 2-0, which the host can still rule on."""

    async with AsyncSessionLocal.begin() as db:
        bracket = (
            await db.execute(select(Brackets).where(Brackets.event_id == event.id))
        ).scalar_one()
        db.add(
            BracketMatches(
                bracket_id=bracket.id,
                code="r0m0",
                round=0,
                slot=0,
                best_of=3,
                entry_a_id=winner.id,
                entry_b_id=runner_up.id,
                status="complete",
                score_a=2,
                score_b=0,
                winner_entry_id=winner.id,
                ready_at=bracket.completed_at,
                completed_at=bracket.completed_at,
            )
        )


async def let_time_pass(event: HostedEvent, time: timedelta) -> None:
    """Moves the event's payout that much closer."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketEvents)
            .where(BracketEvents.id == event.id)
            .values(payout_due_at=BracketEvents.payout_due_at - time)
        )


async def open_event_issue(event: HostedEvent) -> uuid.UUID:
    """A help request, which only the host or an event admin can close."""

    issue = EventIssues(id=uuid.uuid4(), event_id=event.id, type="admin_requested")
    async with AsyncSessionLocal.begin() as db:
        db.add(issue)
    return issue.id


async def remove_profile(account: Account) -> None:
    """Leaves the account and its wallet. The app refuses this while the account is owed money."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(Profiles).where(Profiles.id == account.profile_id))
