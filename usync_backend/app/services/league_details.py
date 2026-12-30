from dataclasses import dataclass
from datetime import date, datetime
from typing import NamedTuple, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import FieldProblems, InvalidFields, required
from app.models.host_data import Season
from app.schemas.brackets import ONE_TEAM_SIZE
from app.schemas.leagues import LeagueFields
from app.services import event_posting, league_parents, lookups
from app.services.event_dates import DEFAULT_TIMEZONE, is_after_last_day, start_of_day
from app.services.listed_leagues import in_year_order

# What a listed league needs that other events don't. Posting one checks its whole form
# (check_league), and editing one only the facts that change (listed_editing), as in listed_rules.
# Whoever posts or edits it is up to the caller.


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
class LeagueDates:
    starts_at: datetime | None
    end_date: date | None
    timezone: str | None


class LeagueTeamSize(NamedTuple):
    """
    ::param players_per_side the 4 of a "4v4", kept on its event
    ::param other_sizes the text of a size that isn't one number, kept on the league
    """

    players_per_side: int | None
    other_sizes: str | None


async def check_league(form: LeagueFields, db: AsyncSession) -> LeagueDetails:
    """
    Refused with every problem at once. Its League Parent can't be renamed, moved to another game or
    deleted until the transaction ends, so save the league in the same one.
    """

    problems = FieldProblems()
    with problems.gathering():
        game = await lookups.game_by_key(form.game, db)
    with problems.gathering():
        size = team_size(form.team_size)
    with problems.gathering():
        dates = _dates_of(form)
    with problems.gathering():
        players_from = region(form.region)
    with problems.gathering():
        league_type = league_parents.league_type_columns(form.league_type)
    group = None
    if form.league_parent is not None:
        with problems.gathering():
            group = await league_parents.parent_to_join(form.league_parent, form.game, db)
    problems.raise_if_any()
    return LeagueDetails(
        game_id=game.id,
        team_size=size.players_per_side,
        starts_at=dates.starts_at,
        end_date=dates.end_date,
        timezone=dates.timezone,
        own={
            "seasons": in_year_order(form.seasons or []),
            "region": players_from,
            "team_size": size.other_sizes,
            "group": group,
            **league_type,
        },
    )


def region(text: str | None) -> str:
    return required(
        text or None,
        "region",
        "Add where the league's players can be from, such as North America.",
    )


def starts_at(start_date: date | None, timezone: str | None) -> datetime | None:
    """The start of its first day, as a league has no time of day. None without a start date."""

    if start_date is None:
        return None
    return start_of_day(start_date, timezone or DEFAULT_TIMEZONE)


def refuse_past_start_date(start_date: date, timezone: str | None) -> None:
    """Today hasn't passed until the day is over, though the league counts as started all day."""

    if is_after_last_day(start_date, timezone or DEFAULT_TIMEZONE, clock.now()):
        raise InvalidFields.one(
            "startDate", "This start date has already passed. Pick a later one."
        )


def dates(
    seasons: list[Season],
    start_date: date | None,
    end_date: date | None,
    timezone: str | None,
    *,
    has_season_text: bool = False,
) -> LeagueDates:
    """
    Refuses a league that doesn't say when it runs, or whose dates can't be right.

    ::param has_season_text it keeps its old season text, which says so instead of seasons or a start
    """

    if start_date is None:
        if end_date is not None:
            raise InvalidFields.one(
                "startDate", "Add the league's start date, or leave out its last day."
            )
        if not seasons and not has_season_text:
            raise InvalidFields.one(
                "seasons", "Pick the seasons the league runs in, or add its start date."
            )
    elif end_date is not None and end_date < start_date:
        raise InvalidFields.one("endDate", "The league can't end before the day it starts.")
    timezone = timezone or (DEFAULT_TIMEZONE if start_date else None)
    return LeagueDates(starts_at(start_date, timezone), end_date, timezone)


def refuse_start_time(start_time: datetime | None) -> None:
    if start_time is not None:
        raise InvalidFields.one(
            "startsAt", "A league has no start time. Give its startDate instead."
        )


def _dates_of(form: LeagueFields) -> LeagueDates:
    problems = FieldProblems()
    with problems.gathering():
        refuse_start_time(form.starts_at)
    with problems.gathering():
        checked = dates(form.seasons or [], form.start_date, form.end_date, form.timezone)
    problems.raise_if_any()
    return checked


def team_size(text: str | None) -> LeagueTeamSize:
    if text is None:
        return LeagueTeamSize(None, None)
    if ONE_TEAM_SIZE.fullmatch(text):
        return LeagueTeamSize(event_posting.players_per_side(text), None)
    return LeagueTeamSize(None, text)
