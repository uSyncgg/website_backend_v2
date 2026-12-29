import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.models.games import Games
from app.models.host_data import Events, LeagueEvents
from app.schemas.events import LeaguesOut
from app.services import event_lifecycle as lifecycle
from app.services.seo_text import seo_text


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
            "seasonality": league.seasonality,
            "details": event.details,
            "region": league.region,
            "team_size": f"{size}v{size}" if size else league.team_size or "",
            "fee_details": event.fee_details,
            "url": event.external_url,
            "header_img": event.header_img,
            "banner_img": event.banner_img,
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
