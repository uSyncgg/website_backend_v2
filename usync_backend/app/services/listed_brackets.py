import uuid

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEntries, BracketEvents, Brackets
from app.models.event_registration import EventPassTiers, EventRegistrations, PassPlayer
from app.models.games import Games
from app.models.host_data import LanEvents
from app.models.users import Profiles
from app.schemas.events import LanBracketOut
from app.schemas.staff_passes import (
    StaffPassBracket,
    StaffPassBracketCreate,
    StaffPassEntrant,
    StaffPassEntrantsOut,
)
from app.services import events, lookups
from app.services.naming import canonical_username, new_public_id

# The bracket uSync staff build for a listed LAN's main event (spec #148). It's a hosted event
# linked to the LAN (bracket_events.listed_lan_id), so it reuses the hosted bracket stack, and is
# hidden from listings. Temporary: listed and hosted events are being merged.

USYNC_HOST_USERNAME = "MattRando"
PASS_ORDER = "pass_order"
# Stands in for a team name missing from a pass order (a competitor pass order always has one).
UNNAMED_TEAM = "Unnamed team"


async def linked_bracket(lan_id: uuid.UUID, db: AsyncSession) -> StaffPassBracket | None:
    """
    The listed LAN's bracket, or None if staff haven't created one.

    ::param lan_id the listed LAN's event id
    ::param db the database session (read-only is fine)
    """

    row = (
        await db.execute(
            select(BracketEvents.public_id, Brackets.status)
            .outerjoin(Brackets, Brackets.event_id == BracketEvents.id)
            .where(BracketEvents.listed_lan_id == lan_id)
        )
    ).first()
    if row is None:
        return None
    public_id, status = row
    return StaffPassBracket.model_validate({"public_id": public_id, "status": status or "draft"})


async def published_bracket(lan_path: str, db: AsyncSession) -> LanBracketOut | None:
    """
    The listed LAN's bracket once staff have published it, for the LAN's own page. A draft stays
    hidden there, as staff are still building it.

    ::param lan_path the listed LAN's path, without its leading "/"
    ::param db the database session

    ::return the bracket, None if it has none published yet, or 404 for an unknown LAN
    """

    lan = await events.get_lan_information(lan_path, db)
    row = (
        await db.execute(
            select(BracketEvents.public_id, Brackets.status)
            .join(Brackets, Brackets.event_id == BracketEvents.id)
            .where(
                BracketEvents.listed_lan_id == lan.event_id,
                Brackets.status.in_(("published", "complete")),
            )
        )
    ).first()
    if row is None:
        return None
    public_id, status = row
    return LanBracketOut.model_validate({"public_id": public_id, "status": status})


async def create_listed_bracket(
    lan_id: uuid.UUID, body: StaffPassBracketCreate, db: AsyncSession
) -> StaffPassBracket:
    """
    Creates the hidden hosted event that holds a listed LAN's bracket: the LAN's name, game and
    venue, the team size of its competitor pass tiers (those that need a team), hosted by
    MattRando, in person, free and with registration closed. No seeding is saved yet.

    ::param lan_id the listed LAN's event id
    ::param body staff's settings
    ::param db the database session

    ::return the new bracket, or 404 for an unknown LAN or one without pass tiers, 409 if it
    already has a bracket or can't have one, 422 for bad settings
    """

    has_tiers = select(EventPassTiers.id).where(EventPassTiers.event_id == LanEvents.event_id)
    # The lock makes a second, concurrent create wait and then see the first bracket.
    lan = await db.scalar(
        select(LanEvents).where(LanEvents.event_id == lan_id, has_tiers.exists()).with_for_update()
    )
    if lan is None:
        raise HTTPException(status_code=404, detail="No listed LAN with pass tiers has this id.")
    if await linked_bracket(lan_id, db) is not None:
        raise HTTPException(status_code=409, detail="This listed LAN already has a bracket.")

    team_size = await _competitor_team_size(lan_id, db)
    game = await _game_of(lan, db)
    fmt = await lookups.bracket_format(body.format, db)
    final_best_of = body.final_best_of if fmt.has_final else None
    if body.best_of % 2 == 0 or (final_best_of is not None and final_best_of % 2 == 0):
        raise HTTPException(status_code=422, detail="Best of has to be odd.")
    host = await _usync_host(db)

    event = BracketEvents(
        id=uuid.uuid4(),
        public_id=new_public_id("evt-"),
        host_profile_id=host.id,
        name=lan.name,
        event_type="lan",
        game_id=game.id,
        format=fmt.key,
        team_size=team_size,
        best_of=body.best_of,
        final_best_of=final_best_of,
        starts_at=body.starts_at,
        location_type="in_person",
        venue=lan.location,
        registration_open=False,
        listed_lan_id=lan_id,
    )
    db.add(event)
    await db.commit()
    return StaffPassBracket(public_id=event.public_id, status="draft")


async def _competitor_team_size(lan_id: uuid.UUID, db: AsyncSession) -> int:
    """The team size every competitor pass tier (one that needs a team) shares."""

    sizes = (
        (
            await db.execute(
                select(EventPassTiers.team_size)
                .where(EventPassTiers.event_id == lan_id, EventPassTiers.requires_team.is_(True))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if not sizes:
        raise HTTPException(
            status_code=409, detail="This listed LAN has no pass tier that needs a team."
        )
    if len(sizes) > 1:
        raise HTTPException(
            status_code=409,
            detail="This listed LAN's pass tiers that need a team have different team sizes.",
        )
    if not 1 <= sizes[0] <= 10:
        raise HTTPException(status_code=409, detail="Brackets take teams of 1 to 10 players.")
    return sizes[0]


async def _game_of(lan: LanEvents, db: AsyncSession) -> Games:
    """The listed LAN's game is free text; it has to name one of uSync's games."""

    game = await db.scalar(select(Games).where(func.lower(Games.name) == lan.game.strip().lower()))
    if game is None:
        raise HTTPException(
            status_code=409, detail=f"Brackets don't support this listed LAN's game, {lan.game}."
        )
    return game


async def _usync_host(db: AsyncSession) -> Profiles:
    host = await db.scalar(
        select(Profiles).where(
            Profiles.type == "host",
            Profiles.canonical_username == canonical_username(USYNC_HOST_USERNAME),
        )
    )
    if host is None:
        raise HTTPException(
            status_code=409,
            detail=f"uSync's host profile, {USYNC_HOST_USERNAME}, is missing.",
        )
    return host


async def list_entrants(lan_id: uuid.UUID, db: AsyncSession) -> StaffPassEntrantsOut:
    """
    The entrant list of a listed LAN's bracket, reconciled with its paid pass orders first while
    the bracket is a draft.

    ::param lan_id the listed LAN's event id
    ::param db a writable database session; this commits the reconcile

    ::return the entrants, or 404 if the LAN has no bracket
    """

    event = await db.scalar(
        select(BracketEvents).where(BracketEvents.listed_lan_id == lan_id).with_for_update()
    )
    if event is None:
        raise HTTPException(status_code=404, detail="This listed LAN has no bracket.")
    await reconcile_entrants(event, db)
    await db.commit()

    bracket = await linked_bracket(lan_id, db)
    if bracket is None:
        raise HTTPException(status_code=404, detail="This listed LAN has no bracket.")
    rows = (
        await db.execute(
            select(BracketEntries, EventRegistrations.team_name)
            .outerjoin(EventRegistrations, EventRegistrations.id == BracketEntries.pass_order_id)
            .where(BracketEntries.event_id == event.id, BracketEntries.source.is_not(None))
            .order_by(BracketEntries.registered_at, BracketEntries.id)
        )
    ).tuples()
    return StaffPassEntrantsOut(
        bracket=bracket,
        team_size=event.team_size,
        entrants=[
            StaffPassEntrant.model_validate(
                {
                    "id": entry.id,
                    "source": entry.source,
                    "pass_order_id": entry.pass_order_id,
                    "name": entry.name,
                    "purchased_name": purchased_name,
                    "gamertags": entry.gamertags,
                    "excluded": entry.excluded,
                }
            )
            for entry, purchased_name in rows
        ],
    )


async def reconcile_entrants(event: BracketEvents, db: AsyncSession) -> None:
    """
    Brings a listed LAN bracket's entrants in line with the LAN's paid competitor pass orders
    (on tiers that need a team) while the bracket is a draft: each new paid order adds an entrant,
    and an entrant whose order is no longer paid is removed (with its draft seed). Entrants that
    stay are left as they are, so staff edits and exclusions survive. Hand-added entrants are
    never touched, and nothing is written to a pass order. Does nothing for a hosted event or a
    published bracket.

    A new order whose name another entrant already has, ignoring case, gets a numbered name
    ("Alpha (2)") so it still enters; staff see its purchased name next to it.

    ::param event the event, row-locked by the caller, who also commits
    ::param db the database session
    """

    if event.listed_lan_id is None:
        return
    status = await db.scalar(select(Brackets.status).where(Brackets.event_id == event.id))
    if status not in (None, "draft"):
        return

    paid = (
        (
            await db.execute(
                select(
                    EventRegistrations.id,
                    EventRegistrations.team_name,
                    EventRegistrations.player_info,
                    EventRegistrations.paid_at,
                    EventRegistrations.created_at,
                )
                .join(EventPassTiers, EventPassTiers.id == EventRegistrations.pass_tier_id)
                .where(
                    EventRegistrations.event_id == event.listed_lan_id,
                    EventRegistrations.payment_status == "paid",
                    EventPassTiers.requires_team.is_(True),
                )
                .order_by(EventRegistrations.paid_at, EventRegistrations.id)
            )
        )
        .tuples()
        .all()
    )
    paid_ids = {order_id for order_id, *_ in paid}

    entries = (
        (
            await db.execute(
                select(BracketEntries).where(
                    BracketEntries.event_id == event.id, BracketEntries.source.is_not(None)
                )
            )
        )
        .scalars()
        .all()
    )
    kept: list[BracketEntries] = []
    for entry in entries:
        if entry.source == PASS_ORDER and entry.pass_order_id not in paid_ids:
            await db.delete(entry)
        else:
            kept.append(entry)
    # Removals go first, so a name they free can be taken by a new order.
    await db.flush()

    taken = {entry.name.lower() for entry in kept}
    entered = {entry.pass_order_id for entry in kept}
    for order_id, team_name, player_info, paid_at, created_at in paid:
        if order_id in entered:
            continue
        name = _free_name((team_name or "").strip() or UNNAMED_TEAM, taken)
        taken.add(name.lower())
        db.add(
            BracketEntries(
                id=uuid.uuid4(),
                event_id=event.id,
                name=name,
                status="signed_up",
                registered_at=paid_at or created_at,
                source=PASS_ORDER,
                pass_order_id=order_id,
                gamertags=_gamertags(player_info),
            )
        )
    await db.flush()


def _free_name(name: str, taken: set[str]) -> str:
    """The name, numbered from 2 until no other entrant has it, ignoring case (taken is lowered)."""

    candidate, number = name, 1
    while candidate.lower() in taken:
        number += 1
        candidate = f"{name} ({number})"
    return candidate


def _gamertags(player_info: list[PassPlayer]) -> list[str]:
    """The buyer's gamertags. Pass order players aren't validated, so skip any that aren't text."""

    gamertags: list[str] = []
    for player in player_info if isinstance(player_info, list) else []:
        gamertag = player.get("gamertag") if isinstance(player, dict) else None
        if isinstance(gamertag, str) and gamertag.strip():
            gamertags.append(gamertag.strip())
    return gamertags
