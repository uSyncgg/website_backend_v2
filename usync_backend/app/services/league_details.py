from dataclasses import dataclass
from datetime import date, datetime
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import FieldProblems, required
from app.models.host_data import Season
from app.schemas.brackets import ONE_TEAM_SIZE
from app.schemas.leagues import LeagueFields
from app.services import event_posting, league_parents, lookups
from app.services.event_dates import DEFAULT_TIMEZONE, start_of_day
from app.services.listed_leagues import in_year_order

# What a listed league needs that other events don't, worked out from its whole form. Whoever posts
# or edits it is up to the caller.


class LeagueColumns(TypedDict):
    """What only a league has, named as the columns of league_events."""

    seasons: list[Season]
    region: str
    team_size: str | None
    group: str | None
    is_hs: bool
    is_college: bool


@dataclass(frozen=True)
class LeagueDetails:
    """
    A league nothing is wrong with. All but `own` are columns of its event.

    ::param team_size None without one, or if it isn't one number, when it's in `own`
    """

    game_id: int
    team_size: int | None
    starts_at: datetime | None
    end_date: date | None
    timezone: str | None
    own: LeagueColumns


@dataclass(frozen=True)
class _Dates:
    starts_at: datetime | None
    end_date: date | None
    timezone: str | None


async def check_league(form: LeagueFields, db: AsyncSession) -> LeagueDetails:
    """
    Refused with every problem at once. Its League Parent can't be renamed, moved to another game or
    deleted until the transaction ends, so save the league in the same one.
    """

    problems = FieldProblems()
    with problems.gathering():
        game = await lookups.game_by_key(form.game, db)
    with problems.gathering():
        one_size, other_sizes = _team_size(form.team_size)
    with problems.gathering():
        dates = _dates(form)
    with problems.gathering():
        region = required(
            form.region or None,
            "region",
            "Add where the league's players can be from, such as North America.",
        )
    with problems.gathering():
        league_type = league_parents.league_type_columns(form.league_type)
    group = None
    if form.league_parent is not None:
        with problems.gathering():
            group = await league_parents.parent_to_join(form.league_parent, form.game, db)
    problems.raise_if_any()
    return LeagueDetails(
        game_id=game.id,
        team_size=one_size,
        starts_at=dates.starts_at,
        end_date=dates.end_date,
        timezone=dates.timezone,
        own={
            "seasons": in_year_order(form.seasons or []),
            "region": region,
            "team_size": other_sizes,
            "group": group,
            **league_type,
        },
    )


def starts_at(form: LeagueFields) -> datetime | None:
    """The start of its first day, as a league has no time of day. None without a start date."""

    if form.start_date is None:
        return None
    return start_of_day(form.start_date, form.timezone or DEFAULT_TIMEZONE)


def _dates(form: LeagueFields) -> _Dates:
    problems = FieldProblems()
    if form.starts_at is not None:
        problems.add("startsAt", "A league has no start time. Give its startDate instead.")
    if form.start_date is None:
        if form.end_date is not None:
            problems.add("startDate", "Add the league's start date, or leave out its last day.")
        elif not form.seasons:
            problems.add("seasons", "Pick the seasons the league runs in, or add its start date.")
    elif form.end_date is not None and form.end_date < form.start_date:
        problems.add("endDate", "The league can't end before the day it starts.")
    problems.raise_if_any()
    timezone = form.timezone or (DEFAULT_TIMEZONE if form.start_date else None)
    return _Dates(starts_at(form), form.end_date, timezone)


def _team_size(team_size: str | None) -> tuple[int | None, str | None]:
    """The 4 of a "4v4", or else the text of a size that isn't one number."""

    if team_size is None:
        return None, None
    if ONE_TEAM_SIZE.fullmatch(team_size):
        return event_posting.players_per_side(team_size), None
    return None, team_size
