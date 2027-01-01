import uuid
from typing import Literal, TypedDict

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.core.errors import NotFound
from app.models.brackets import BracketEvents
from app.models.games import GameModes, Games, GameTitles
from app.models.host_data import Events, LanEvents, PrizeBasis, Region, TournamentEvents
from app.models.users import Profiles
from app.schemas.brackets import DEFAULT_ENTRY_FEE_TEXT
from app.schemas.events import LanInformationOut, ListedTournamentOut, TournamentOut
from app.services import BASE_URL
from app.services import event_lifecycle as lifecycle
from app.services.bracket_access import bracket_event_of
from app.services.event_identity import team_size_of
from app.services.event_images import shown_images
from app.services.listed_lans import (
    entry_fee_line,
    host_written_details,
    lan_facts,
    lan_or_404,
    lan_page,
    listed_and_hosted_lans,
    prize_line,
    shown_details,
    shown_fee_details,
)
from app.services.naming import profile_summary
from app.services.pass_orders import tiers_on_sale
from app.services.seo_text import seo_text
from app.services.stage_names import Stage

# LANs' and tournaments' information pages, whose address stays the same when a listed event
# converts to hosted. The live site shows `url` as "Join Now" for either kind, so a hosted event's
# is its bracket's public page. Also a game's listed tournaments, whose cards say what those pages
# do.


class _HostedFacts(TypedDict):
    """The fields of an InformationPage, and its `url`, for a hosted event."""

    hosting: Literal["hosted"]
    bracket_public_id: str
    stage: Stage
    url: str


class _HostedTournamentFacts(TypedDict):
    """The fields of TournamentOut that a hosted tournament's bracket decides."""

    platform: str
    best_of: int
    regions: list[Region]
    skills: list[str]


class _Cost(TypedDict):
    """The fields of an InformationPage that say what an event costs and pays."""

    staff_fee_details: list[str]
    entry_fee_cents: int | None
    prize_cents: int | None
    prize_basis: PrizeBasis | None
    entry_fee_text: str | None
    prize_text: str | None


async def lan_information_page(path: str, db: AsyncSession) -> LanInformationOut:
    """
    ::param path the LAN's path, without its leading "/"
    """

    lan = await lan_or_404(listed_and_hosted_lans(), path, db)
    if lan.event.hosting == "hosted":
        return await _hosted_lan_page(lan, db)
    return LanInformationOut.model_validate(
        lan_page(lan).model_dump()
        | _listed_cost(lan.event)
        | {
            "hosting": "listed",
            "bracket_public_id": None,
            "team_size": team_size_of(lan.event),
            "passes_on_sale": bool(await tiers_on_sale(lan.event_id, db)),
        }
    )


async def _hosted_lan_page(lan: LanEvents, db: AsyncSession) -> LanInformationOut:
    event = lan.event
    bracket = await bracket_event_of(event, db)
    is_past = await db.scalars(select(lifecycle.past_event_clause()).where(Events.id == event.id))
    return LanInformationOut.model_validate(
        {
            **lan_facts(lan),
            **await _hosted_facts(bracket, db),
            **_hosted_cost(bracket),
            "team_size": team_size_of(event),
            "details": host_written_details(event),
            "fee_details": _hosted_fee_details(bracket),
            "archived": is_past.one(),
            # Or the live site's "Join Now" would lead to the LAN's passes instead of `url`.
            "usync_pass": False,
            "passes_on_sale": False,
        }
    )


async def tournament_information_page(path: str, db: AsyncSession) -> TournamentOut:
    """
    Scraped tournaments aren't events, so they have no page here.

    ::param path the tournament's path, without its leading "/"
    """

    row = (
        await db.execute(
            select(
                Events,
                TournamentEvents,
                BracketEvents,
                Games.name,
                GameTitles.name,
                GameModes.name,
                Profiles,
            )
            .join(Games, Games.id == Events.game_id)
            .outerjoin(TournamentEvents, TournamentEvents.event_id == Events.id)
            .outerjoin(BracketEvents, BracketEvents.event_id == Events.id)
            .outerjoin(
                GameTitles,
                GameTitles.id
                == func.coalesce(TournamentEvents.game_title_id, BracketEvents.game_title_id),
            )
            .outerjoin(
                GameModes,
                GameModes.id
                == func.coalesce(TournamentEvents.game_mode_id, BracketEvents.game_mode_id),
            )
            .outerjoin(Profiles, Profiles.id == Events.host_profile_id)
            .where(Events.event_type == "tournament", Events.path == f"/{path}")
            # A bracket's own join to its event would leave out events with no bracket.
            .options(contains_eager(BracketEvents.event))
        )
    ).first()
    if row is None:
        raise NotFound(f"Event not found: /{path}")
    event, listed, bracket, game, game_title, game_mode, host = row
    facts = {
        "event_id": event.id,
        "name": event.name,
        "description": event.description,
        "host": profile_summary(host) if host else None,
        "has_owner": event.user_id is not None,
        "game": game,
        "game_title": game_title,
        "game_mode": game_mode,
        "team_size": team_size_of(event),
        "starts_at": event.starts_at,
        "end_date": event.end_date,
        "timezone": event.timezone,
        **shown_images(event),
        "verified": event.is_verified,
        "path": event.path,
        **seo_text(event, game=game),
    }
    if event.hosting == "hosted":
        return TournamentOut.model_validate(
            facts
            | await _hosted_facts(bracket, db)
            | _hosted_tournament_facts(bracket)
            | _hosted_cost(bracket)
            | {
                "details": host_written_details(event),
                "fee_details": _hosted_fee_details(bracket),
            }
        )
    return TournamentOut.model_validate(
        facts
        | _listed_cost(event)
        | {
            "hosting": "listed",
            "bracket_public_id": None,
            "stage": lifecycle.listed_stage_of(event),
            "url": event.external_url,
            "platform": listed.platform,
            "best_of": listed.best_of,
            "regions": listed.regions,
            "skills": listed.skills,
            "details": shown_details(event),
            "fee_details": shown_fee_details(event),
        }
    )


def _every_listed_tournament() -> Select[tuple[Events]]:
    """Past and Cancelled Events included."""

    return select(Events).where(Events.event_type == "tournament", Events.hosting == "listed")


async def listed_tournament(event_id: uuid.UUID, db: AsyncSession) -> Events | None:
    return (await db.scalars(_every_listed_tournament().where(Events.id == event_id))).first()


async def listed_tournaments(game: str, db: AsyncSession) -> list[ListedTournamentOut]:
    """
    A game's listed tournaments, without Past and Cancelled Events, soonest first.

    ::param game the name of one of uSync's games
    """

    events = await db.scalars(
        _every_listed_tournament()
        .join(Events.game)
        .where(Games.name == game, lifecycle.in_listings_clause())
        .order_by(Events.starts_at, Events.id)
    )
    return [
        ListedTournamentOut.model_validate(
            _listed_cost(event)
            | {
                "event_id": event.id,
                "name": event.name,
                "path": event.path,
                "hosting": "listed",
                "bracket_public_id": None,
                "stage": lifecycle.listed_stage_of(event),
                "team_size": team_size_of(event),
                "starts_at": event.starts_at,
            }
        )
        for event in events
    ]


def _listed_cost(event: Events) -> _Cost:
    return {
        "staff_fee_details": event.fee_details,
        "entry_fee_cents": event.entry_fee_cents,
        "prize_cents": event.prize_cents,
        "prize_basis": event.prize_basis,
        "entry_fee_text": None,
        "prize_text": None,
    }


def _hosted_tournament_facts(bracket: BracketEvents) -> _HostedTournamentFacts:
    return {
        "platform": bracket.platform,
        "best_of": bracket.best_of,
        "regions": [],
        "skills": [],
    }


def _hosted_cost(bracket: BracketEvents) -> _Cost:
    return {
        "staff_fee_details": [],
        "entry_fee_cents": 0 if _has_no_entry_fee(bracket) else bracket.entry_fee_cents,
        "prize_cents": bracket.guarantee_cents,
        "prize_basis": _prize_basis(bracket),
        "entry_fee_text": _entry_fee_text(bracket),
        "prize_text": bracket.prize or None,
    }


async def _hosted_facts(bracket: BracketEvents, db: AsyncSession) -> _HostedFacts:
    return {
        "hosting": "hosted",
        "bracket_public_id": bracket.public_id,
        "stage": await lifecycle.hosted_stage_of(bracket, db),
        "url": f"{BASE_URL}/brackets/{bracket.public_id}",
    }


def _hosted_fee_details(bracket: BracketEvents) -> list[str]:
    entry_fee_text = _entry_fee_text(bracket)
    if bracket.entry_fee_cents or entry_fee_text is None:
        lines = [entry_fee_line(bracket.entry_fee_cents)]
    else:
        lines = [entry_fee_text]
    prize_basis = _prize_basis(bracket)
    if prize_basis:
        lines.append(prize_line(bracket.guarantee_cents, prize_basis))
    elif bracket.prize:
        lines.append(bracket.prize)
    return lines


def _has_no_entry_fee(bracket: BracketEvents) -> bool:
    # With no entry fee through the wallet, the host's own words can still name a price, such as
    # its passes'.
    return not bracket.entry_fee_cents and _entry_fee_text(bracket) is None


def _entry_fee_text(bracket: BracketEvents) -> str | None:
    # Every event is given the default, even one that charges a fee.
    return None if bracket.entry_fee in ("", DEFAULT_ENTRY_FEE_TEXT) else bracket.entry_fee


def _prize_basis(bracket: BracketEvents) -> PrizeBasis | None:
    """A hosted event's prize funding, in the words listed events use."""

    match bracket.prize_funding:
        case None:
            return None
        case "guaranteed":
            return "guaranteed"
        case _:
            return "entrant_based"
