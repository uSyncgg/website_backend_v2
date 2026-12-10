import uuid

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEvents, Brackets
from app.models.event_registration import EventPassTiers
from app.models.games import Games
from app.models.host_data import LanEvents
from app.models.users import Profiles
from app.schemas.staff_passes import StaffPassBracket, StaffPassBracketCreate
from app.services import lookups
from app.services.naming import canonical_username, new_public_id

# The bracket uSync staff build for a listed LAN's main event (spec #148). It's a hosted event
# linked to the LAN (bracket_events.listed_lan_id), so it reuses the hosted bracket stack, and is
# hidden from listings. Temporary: listed and hosted events are being merged.

USYNC_HOST_USERNAME = "MattRando"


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
