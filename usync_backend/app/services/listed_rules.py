from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import FieldProblems, InvalidFields, required
from app.models.host_data import PrizeBasis, Region
from app.schemas.event_drafts import DraftEventType
from app.services import event_posting, lookups
from app.services.event_dates import is_after_last_day

# What each fact of a listed event has to follow. Posting one checks them all (listed_publishing),
# and editing one only those that change (listed_editing), so an older event that breaks today's rules
# can still have a typo fixed. Each raises InvalidFields.


@dataclass(frozen=True)
class Prize:
    cents: int | None
    basis: PrizeBasis | None


def external_url(url: str | None) -> str:
    return required(url, "externalUrl", "Add the link to where the event is run.")


def check_cost(
    event_type: DraftEventType | None, entry_fee_cents: int | None, fee_bullets: list[str] | None
) -> None:
    """
    Refuses an event that doesn't say what it costs.

    ::param fee_bullets what it costs in bullets, which can stand in for the entry fee. None if
        whoever fills in the form can't write any
    """

    if event_type == "league" and fee_bullets is not None:
        if not fee_bullets:
            raise InvalidFields.one("feeDetails", "Add at least one fee bullet.")
    elif entry_fee_cents is None and not fee_bullets:
        raise InvalidFields.one(
            "entryFeeCents",
            "Add the entry fee per player, or 0 if it's free."
            if fee_bullets is None
            else "Add the entry fee per player, 0 if it's free, or a fee bullet.",
        )


def prize(cents: int | None, basis: PrizeBasis | None) -> Prize:
    # A prize of 0 is no prize.
    if cents == 0 or (cents is None and basis is None):
        return Prize(None, None)
    problems = FieldProblems()
    with problems.gathering():
        cents = required(cents, "prizeCents", "Add how much the prize pool is.")
    with problems.gathering():
        basis = required(
            basis,
            "prizeBasis",
            "Pick whether the prize pool is guaranteed or based on entrants.",
        )
    problems.raise_if_any()
    return Prize(cents, basis)


def last_day_of_lan(end_date: date | None) -> date:
    return required(end_date, "endDate", "Pick the event's last day.")


def refuse_end_before_start(end_date: date, timezone: str, starts_at: datetime | None) -> None:
    if starts_at and is_after_last_day(end_date, timezone, starts_at):
        raise InvalidFields.one("endDate", "The event can't end before the day it starts.")


def check_optional_last_day(
    end_date: date | None, timezone: str | None, starts_at: datetime | None
) -> None:
    if end_date is None:
        return
    timezone = required(timezone, "timezone", "Pick the timezone the last day is in.")
    refuse_end_before_start(end_date, timezone, starts_at)


async def tournament_game(
    game: str | None, title: str | None, mode: str | None, db: AsyncSession
) -> lookups.PickedGame:
    """What a listed tournament is played on, from the keys picked."""

    event_posting.check_tournament_game("tournament", game)
    return await lookups.resolve_listed_game(game, title, mode, db)


def regions(picked: list[Region] | None) -> list[Region]:
    picked = required(picked or None, "regions", "Pick at least one region.")
    if "ALL" in picked and len(picked) > 1:
        raise InvalidFields.one("regions", "Pick either all regions or specific ones, not both.")
    return picked


def skills[Skill: str](picked: list[Skill] | None) -> list[Skill]:
    return required(picked or None, "skills", "Add at least one skill level.")
