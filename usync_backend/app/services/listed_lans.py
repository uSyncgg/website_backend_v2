import uuid

from fastapi import HTTPException
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.models.games import Games
from app.models.host_data import Events, LanEvents
from app.schemas.events import LansOut
from app.services import event_lifecycle as lifecycle
from app.services.event_dates import listed_lan_dates
from app.services.event_identity import team_size_label
from app.services.event_money import money

# What the API calls the game of a LAN that has none.
CONVENTIONS = "Conventions"


def listed_lans() -> Select[tuple[LanEvents]]:
    """
    Every listed LAN, with its event and game loaded. Start every listed LAN query here: hosted
    LANs are in lan_events too, and can't be shown, claimed or sold passes for as listings.
    Past and Cancelled Events are included. Filter on LanEvents, Events or Games.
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


async def listed_lan_or_404(
    lans: Select[tuple[LanEvents]], path: str, db: AsyncSession
) -> LanEvents:
    """
    The one of these listed LANs with this path, or a 404.

    ::param lans listed_lans(), or listed_lans_of() a game
    ::param path the LAN's path, without its leading "/"
    """

    lan = (await db.scalars(lans.where(Events.path == f"/{path}"))).first()
    if lan is None:
        raise HTTPException(status_code=404, detail=f"Event not found: /{path}")
    return lan


def _is_host_posted(event: Events) -> bool:
    """
    Whether a listing was published from a Draft Event, so its page has to be written from what
    its host filled in. Listings uSync wrote already say it all in their details.
    """

    # Publishing always stores an entry fee, 0 if it's free, and nothing else sets a listed
    # event's. Its owner and host profile can't tell: claiming a listing gives it an owner, and
    # deleting the account or profile takes them away.
    return event.entry_fee_cents is not None


def _details(event: Events) -> list[str]:
    if not _is_host_posted(event):
        return event.details
    lines = [line.strip() for line in event.description.splitlines() if line.strip()]
    if event.team_size:
        lines.append(team_size_label(event.team_size))
    return lines


def _fee_details(event: Events) -> list[str]:
    if not _is_host_posted(event):
        return event.fee_details
    lines: list[str] = []
    if event.entry_fee_cents:
        payer = "player" if event.game_id else "person"
        lines.append(f"{money(event.entry_fee_cents)} per {payer}")
    else:
        lines.append("Free entry")
    if event.prize_cents:
        basis = "guaranteed" if event.prize_basis == "guaranteed" else "based on entrants"
        lines.append(f"{money(event.prize_cents)} prize pool, {basis}")
    return lines


def lan_page(lan: LanEvents) -> LansOut:
    """
    What the API shows of a listed LAN.

    ::param lan a row from listed_lans()

    ::return the LAN, which is safe to keep once the database session is closed
    """

    event = lan.event
    stage = lifecycle.listed_stage_of(event)
    return LansOut.model_validate(
        {
            "event_id": lan.event_id,
            "name": event.name,
            "date": listed_lan_dates(event),
            "location": lan.location,
            "details": _details(event),
            "fee_details": _fee_details(event),
            "url": event.external_url,
            "header_img": event.header_img,
            "banner_img": event.banner_img,
            "verified": event.verified,
            "stage": stage,
            "archived": stage == "complete",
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
