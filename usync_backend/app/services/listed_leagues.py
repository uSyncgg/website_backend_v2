import uuid
from collections.abc import Collection
from datetime import date
from typing import TypedDict, get_args

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.models.games import Games
from app.models.host_data import Events, LeagueEvents, Season
from app.schemas.events import LeaguesOut
from app.services import event_lifecycle as lifecycle
from app.services.event_dates import event_dates, event_timezone, first_day
from app.services.event_images import shown_images
from app.services.listed_lans import description_lines
from app.services.seo_text import seo_text

_SEASONS: tuple[Season, ...] = get_args(Season)


class _LeagueDates(TypedDict):
    start_date: date | None
    end_date: date | None
    timezone: str | None


def listed_leagues() -> Select[tuple[LeagueEvents]]:
    """
    Every listed league, divisions, Past and Cancelled Events included, with its event and game loaded. Start every listed
    league query here: hosted leagues can't be shown or claimed as listings. Filter on
    LeagueEvents, Events or Games.
    """

    return (
        select(LeagueEvents)
        .join(LeagueEvents.event)
        .join(Events.game)
        .where(Events.hosting == "listed")
        .options(contains_eager(LeagueEvents.event).contains_eager(Events.game))
    )


def listed_leagues_of(game: str) -> Select[tuple[LeagueEvents]]:
    """The listed leagues of one of uSync's games, by its name."""

    return listed_leagues().where(Games.name == game)


async def listed_league(event_id: uuid.UUID, db: AsyncSession) -> LeagueEvents | None:
    return (await db.scalars(listed_leagues().where(LeagueEvents.event_id == event_id))).first()


def league_page(league: LeagueEvents) -> LeaguesOut:
    """
    What the API shows of a listed league.

    ::param league a row from listed_leagues()

    ::return the league, which is safe to keep once the database session is closed
    """

    event = league.event
    size = event.team_size
    game = event.game.name if event.game else None
    return LeaguesOut.model_validate(
        {
            "event_id": league.event_id,
            "name": event.name,
            "seasonality": _when_it_runs(league),
            "seasons": in_year_order(league.seasons),
            "season_text": league.seasonality,
            **_dates(event),
            # Not its team size, as a LAN's are without bullets: a league shows that on its own.
            "details": event.details or description_lines(event),
            "region": league.region,
            "team_size": f"{size}v{size}" if size else league.team_size or "",
            "fee_details": event.fee_details,
            "url": event.external_url,
            **shown_images(event),
            "verified": event.is_verified,
            "stage": lifecycle.listed_stage_of(event),
            "path": event.path,
            "group": league.group,
            "is_hs": league.is_hs,
            "is_college": league.is_college,
            "game": game,
            **seo_text(event, game=game),
        }
    )


def in_year_order(seasons: Collection[Season]) -> list[Season]:
    return [season for season in _SEASONS if season in seasons]


def _when_it_runs(league: LeagueEvents) -> str:
    """The one text the live site shows for when a league runs, whichever way it says so."""

    if league.seasonality is not None:
        return league.seasonality
    if league.seasons:
        return _seasons_text(in_year_order(league.seasons))
    dates = event_dates(league.event)
    if dates is None:
        raise ValueError(f"League {league.event_id} has no seasons, season text or start")
    return dates


def _seasons_text(seasons: list[Season]) -> str:
    """Such as "Annual Spring, Summer, and Fall Seasons", which most leagues' old text said."""

    *others, last = [season.capitalize() for season in seasons]
    if not others:
        return f"Annual {last} Season"
    comma = "," if len(others) > 1 else ""
    return f"Annual {', '.join(others)}{comma} and {last} Seasons"


def _dates(event: Events) -> _LeagueDates:
    if event.starts_at is None or lifecycle.between_seasons(event):
        return {"start_date": None, "end_date": None, "timezone": None}
    return {
        "start_date": first_day(event),
        "end_date": event.end_date,
        "timezone": event_timezone(event),
    }
