import uuid

from fastapi import HTTPException
from sqlalchemy import ColumnElement, Select, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.models.games import Games
from app.models.host_data import Events, LanEvents, PrizeBasis
from app.schemas.events import LansOut
from app.services import event_lifecycle as lifecycle
from app.services.event_dates import lan_dates
from app.services.event_identity import team_size_label
from app.services.event_images import ShownImages, shown_images
from app.services.event_money import money
from app.services.lan_address import pin_is_approximate
from app.services.seo_text import SeoText, seo_text

# What the API calls the game of a LAN that has none.
CONVENTIONS = "Conventions"


class LanFacts(ShownImages, SeoText):
    """The fields of LanFields that a listed and a hosted LAN show the same way."""

    event_id: uuid.UUID
    name: str | None
    date: str
    location: str
    verified: bool
    path: str | None
    lat: float
    long: float
    pin_is_approximate: bool
    game: str


def is_convention(event: Events) -> bool:
    return event.event_type == "lan" and event.game_id is None


def convention_clause() -> ColumnElement[bool]:
    """is_convention as a SQL condition on Events, for queries."""

    return and_(Events.event_type == "lan", Events.game_id.is_(None))


def listed_and_hosted_lans() -> Select[tuple[LanEvents]]:
    """
    Every LAN, with its event and game loaded. Past and Cancelled Events are included. Filter on
    LanEvents, Events or Games.
    """

    return (
        select(LanEvents)
        .join(LanEvents.event)
        .outerjoin(Events.game)
        .options(contains_eager(LanEvents.event).contains_eager(Events.game))
    )


def listed_lans() -> Select[tuple[LanEvents]]:
    """
    listed_and_hosted_lans, but only the listed ones. Start every listed LAN query here: hosted
    LANs can't be listed, claimed or sold passes for as listings.
    """

    return listed_and_hosted_lans().where(Events.hosting == "listed")


def listed_lans_of(game: str) -> Select[tuple[LanEvents]]:
    """The listed LANs of one of uSync's games, by its name, or the conventions."""

    if game == CONVENTIONS:
        return listed_lans().where(convention_clause())
    return listed_lans().where(Games.name == game)


async def listed_lan(event_id: uuid.UUID, db: AsyncSession) -> LanEvents | None:
    return (await db.scalars(listed_lans().where(LanEvents.event_id == event_id))).first()


async def listed_lan_at(path: str, db: AsyncSession) -> LanEvents | None:
    """The listed LAN whose page is /lans/{path}."""

    return (await db.scalars(listed_lans().where(Events.path == f"/{path}"))).first()


async def lan_or_404(lans: Select[tuple[LanEvents]], path: str, db: AsyncSession) -> LanEvents:
    """
    The one of these LANs with this path, or a 404.

    ::param lans listed_and_hosted_lans(), listed_lans(), or listed_lans_of() a game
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
    return host_written_details(event)


def host_written_details(event: Events) -> list[str]:
    """An event's details, written from what its host filled in."""

    lines = [line.strip() for line in event.description.splitlines() if line.strip()]
    if event.team_size:
        lines.append(team_size_label(event.team_size))
    return lines


def _fee_details(event: Events) -> list[str]:
    if not _is_host_posted(event):
        return event.fee_details
    lines = [
        entry_fee_line(event.entry_fee_cents, payer="person" if is_convention(event) else "player")
    ]
    if event.prize_cents:
        lines.append(prize_line(event.prize_cents, event.prize_basis))
    return lines


def entry_fee_line(cents: int | None, *, payer: str = "player") -> str:
    return f"{money(cents)} per {payer}" if cents else "Free entry"


def prize_line(cents: int | None, basis: PrizeBasis | None) -> str:
    """::param cents None if the prize pool has no set amount, as when entry fees pay for it"""

    pool = f"{money(cents)} prize pool," if cents else "Prize pool"
    return f"{pool} {'guaranteed' if basis == 'guaranteed' else 'based on entrants'}"


def lan_game(event: Events) -> str:
    return event.game.name if event.game else CONVENTIONS


def lan_facts(lan: LanEvents) -> LanFacts:
    event = lan.event
    return {
        "event_id": lan.event_id,
        "name": event.name,
        "date": lan_dates(event),
        "location": lan.location,
        **shown_images(event),
        "verified": event.is_verified,
        "path": event.path,
        # The map leaves out a LAN at 0, 0.
        "lat": lan.lat or 0.0,
        "long": lan.long or 0.0,
        "pin_is_approximate": pin_is_approximate(lan),
        "game": lan_game(event),
        **seo_text(event, game=event.game.name if event.game else None, location=lan.location),
    }


def lan_page(lan: LanEvents) -> LansOut:
    """
    What the API shows of a listed LAN.

    ::param lan a row from listed_lans()

    ::return the LAN, which is safe to keep once the database session is closed
    """

    event = lan.event
    return LansOut.model_validate(
        lan_facts(lan)
        | {
            "details": _details(event),
            "fee_details": _fee_details(event),
            "url": event.external_url,
            "stage": lifecycle.listed_stage_of(event),
            "archived": lifecycle.is_past_listed_event(event),
            "usync_pass": lan.usync_pass,
        }
    )
