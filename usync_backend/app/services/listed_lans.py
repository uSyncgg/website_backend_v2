import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.models.games import Games
from app.models.host_data import Events, LanEvents
from app.schemas.events import LansOut
from app.services.event_dates import listed_lan_dates

# What the API calls the game of a LAN that has none.
CONVENTIONS = "Conventions"


def listed_lans() -> Select[tuple[LanEvents]]:
    """
    Every listed LAN, with its event and game loaded. Start every listed LAN query here: hosted
    LANs are in lan_events too, and can't be shown, claimed or sold passes for as listings.
    Archived and cancelled ones are included. Filter on LanEvents, Events or Games.
    """

    return (
        select(LanEvents)
        .join(LanEvents.event)
        .outerjoin(Events.game)
        .where(Events.hosting == "listed")
        .options(contains_eager(LanEvents.event).contains_eager(Events.game))
    )


def listed_lans_of(game: str) -> Select[tuple[LanEvents]]:
    """The listed LANs of one of uSync's games, by its name, or the conventions."""

    if game == CONVENTIONS:
        return listed_lans().where(Events.game_id.is_(None))
    return listed_lans().where(Games.name == game)


async def listed_lan(event_id: uuid.UUID, db: AsyncSession) -> LanEvents | None:
    return (await db.scalars(listed_lans().where(LanEvents.event_id == event_id))).first()


async def listed_lan_at(path: str, db: AsyncSession) -> LanEvents | None:
    """The listed LAN whose page is /lans/{path}."""

    return (await db.scalars(listed_lans().where(Events.path == f"/{path}"))).first()


def lan_page(lan: LanEvents) -> LansOut:
    """
    What the API shows of a listed LAN.

    ::param lan a row from listed_lans()

    ::return the LAN, which is safe to keep once the database session is closed
    """

    event = lan.event
    return LansOut.model_validate(
        {
            "event_id": lan.event_id,
            "name": event.name,
            "date": listed_lan_dates(event),
            "location": lan.location,
            "details": event.details,
            "fee_details": event.fee_details,
            "url": event.external_url,
            "header_img": event.header_img,
            "banner_img": event.banner_img,
            "verified": event.verified,
            "archived": event.archived,
            "path": event.path,
            # The map leaves out a LAN at 0, 0.
            "lat": lan.lat or 0.0,
            "long": lan.long or 0.0,
            "game": event.game.name if event.game else CONVENTIONS,
            "seo_title": event.seo_title,
            "seo_description": event.seo_description,
            "usync_pass": lan.usync_pass,
        }
    )
