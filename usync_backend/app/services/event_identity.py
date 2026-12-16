import uuid
from collections.abc import Collection
from datetime import datetime
from typing import NamedTuple, TypedDict, Unpack

from sqlalchemy import Select, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEvents
from app.models.games import Games
from app.models.host_data import Events, LanEvents, LeagueParentEvents
from app.models.pass_orders import EventPassTiers
from app.services.event_dates import check_starts_by_end_date
from app.services.event_paths import candidate_paths

# An event with a bracket is two rows: `events` is its identity and holds the facts every event
# has, and `bracket_events` holds what running the bracket needs (ADR 0002). Creating, locking,
# changing the shared facts of, and deleting the two together all go through here.
#
# Temporary: bracket_events still has its own copy of the shared facts, which most code reads, so
# each is written to both. Once nothing reads the copies, only this module stops writing them.
#
# A bracket uSync staff build for a listed LAN has the LAN's own event, which stays when the bracket
# is deleted. The LAN may also be cancelled on its own, so only an event with a cancel_reason says
# its bracket is cancelled.
#
# Lock order, everywhere: events, then bracket_events, then anything else (wallets last).


class SharedFacts(TypedDict, total=False):
    """The shared facts of an event with a bracket that can change."""

    name: str
    description: str
    starts_at: datetime
    cancelled_at: datetime
    cancel_reason: str
    venue: str  # Of a LAN. Other events have none.


class BracketFacts(NamedTuple):
    """
    The shared facts every event with a bracket has. On `events` they can be null, as some listed
    events don't have them all.
    """

    name: str
    game_id: int
    starts_at: datetime
    team_size: int


def facts_of(bracket: BracketEvents) -> BracketFacts:
    """The facts as stored on the bracket's event."""

    event = bracket.event
    if (
        event.name is None
        or event.game_id is None
        or event.starts_at is None
        or event.team_size is None
    ):
        raise ValueError(f"Event {event.id} has a bracket, but no name, game, start or team size")
    return BracketFacts(event.name, event.game_id, event.starts_at, event.team_size)


async def venues_of(brackets: Collection[BracketEvents], db: AsyncSession) -> dict[uuid.UUID, str]:
    """{ bracket id: venue }. A LAN's is its location; other events keep theirs on the bracket."""

    lan_ids = [bracket.event_id for bracket in brackets if bracket.event.event_type == "lan"]
    locations: dict[uuid.UUID, str] = {}
    if lan_ids:
        rows = await db.execute(
            select(LanEvents.event_id, LanEvents.location).where(LanEvents.event_id.in_(lan_ids))
        )
        locations = dict(rows.tuples().all())
    return {bracket.id: locations.get(bracket.event_id, bracket.venue) for bracket in brackets}


async def add_hosted_event(event: BracketEvents, owner_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Adds a new hosted event: its `events` row with a path of its own, a LAN's venue, and its
    bracket_events row. Flushes; the caller commits. If another event with the same name is being
    created right now, this waits to see whether that one takes the path.

    ::param event the new row, not yet added to the session
    ::param owner_id the account of its host profile
    """

    event.event_id = uuid.uuid4()
    facts = {
        "id": event.event_id,
        "user_id": owner_id,
        "hosting": "hosted",
        "event_type": event.event_type,
        "name": event.name,
        "host_profile_id": event.host_profile_id,
        "game_id": event.game_id,
        "starts_at": event.starts_at,
        "team_size": event.team_size,
        # Not set yet if the caller left it to the column's default.
        "description": event.description or "",
        "cancelled_at": event.cancelled_at,
        "cancel_reason": event.cancel_reason,
    }
    parent_paths = await _league_parent_paths(event, db)
    for path in candidate_paths(event.name, event.event_type):
        if path in parent_paths:
            continue
        # A clash inserts nothing rather than failing, which would undo the whole transaction.
        added = await db.scalar(
            insert(Events).values(**facts, path=path).on_conflict_do_nothing().returning(Events.id)
        )
        if added is not None:
            break
    if event.event_type == "lan":
        db.add(LanEvents(event_id=event.event_id, location=event.venue or ""))
    event.event = await db.get_one(Events, event.event_id)
    db.add(event)
    await db.flush()


async def add_listed_lan_bracket(bracket: BracketEvents, lan: LanEvents, db: AsyncSession) -> None:
    """
    Adds the bracket uSync staff build for a listed LAN, on the LAN's own event. The bracket takes
    the LAN's name, game, host and venue, and the LAN takes the bracket's start time and team size.
    Refused if the bracket starts after the LAN's last day. Flushes; the caller commits.

    ::param bracket the new row, without those facts, not yet added to the session
    ::param lan the LAN, with its event loaded and locked by the caller
    """

    event = lan.event
    if event.name is None or event.game_id is None:
        raise ValueError(f"Event {event.id} has no name or game, so it can't have a bracket")
    check_starts_by_end_date(event, bracket.starts_at)
    bracket.event_id = bracket.listed_lan_id = event.id
    bracket.event = event
    bracket.name = event.name
    bracket.event_type = event.event_type
    bracket.game_id = event.game_id
    bracket.host_profile_id = event.host_profile_id
    bracket.venue = lan.location
    event.starts_at = bracket.starts_at
    event.team_size = bracket.team_size
    if event.cancel_reason is not None:
        # Left by a cancelled bracket that's since been deleted. This one isn't cancelled.
        event.cancelled_at = event.cancel_reason = None
    db.add(bracket)
    await db.flush()


async def _league_parent_paths(event: BracketEvents, db: AsyncSession) -> set[str]:
    """
    For a league, the paths of its game's league parents: they share the leagues' URLs, and are
    looked up first. Some are stored without their leading slash.
    """

    if event.event_type != "league":
        return set()
    paths = await db.scalars(
        select(LeagueParentEvents.path)
        .join(Games, Games.name == LeagueParentEvents.game)
        .where(Games.id == event.game_id)
    )
    return {f"/{path.strip('/').lower()}" for path in paths}


async def lock_events(
    query: Select[tuple[BracketEvents]], db: AsyncSession, *, skip_locked: bool = False
) -> list[BracketEvents]:
    """
    Locks the events the query finds, each with its bracket, for the rest of the transaction.

    ::param query a select of BracketEvents
    ::param skip_locked leave out events another transaction has locked, instead of waiting

    ::return the events as they are once locked, without any that no longer match the query
    """

    found = (
        await db.execute(query.with_only_columns(BracketEvents.id, BracketEvents.event_id))
    ).tuples()
    event_ids = {bracket_id: event_id for bracket_id, event_id in found}
    if not event_ids:
        return []
    # key_share, so it doesn't hold up pass orders, whose foreign key check locks the event too.
    # In id order, so two of these at once can't each hold an event the other is waiting for.
    locked = set(
        await db.scalars(
            select(Events.id)
            .where(Events.id.in_(event_ids.values()))
            .order_by(Events.id)
            .with_for_update(key_share=True, skip_locked=skip_locked)
        )
    )
    lockable = [bracket_id for bracket_id, event_id in event_ids.items() if event_id in locked]
    # populate_existing, or an event this session already loaded would keep its old values.
    events = await db.scalars(
        query.where(BracketEvents.id.in_(lockable))
        .with_for_update(of=BracketEvents, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )
    return list(events)


async def change_facts(
    event: BracketEvents, db: AsyncSession, **facts: Unpack[SharedFacts]
) -> None:
    """
    Changes an event's shared facts everywhere they're kept. The caller has locked it. Refused if
    it would start after its end date.
    """

    if "starts_at" in facts:
        check_starts_by_end_date(event.event, facts["starts_at"])
    for fact, value in facts.items():
        setattr(event, fact, value)
    on_event = {fact: value for fact, value in facts.items() if fact != "venue"}
    if on_event:
        await db.execute(update(Events).where(Events.id == event.event_id).values(on_event))
    if "venue" in facts:
        await db.execute(
            update(LanEvents)
            .where(LanEvents.event_id == event.event_id)
            .values(location=facts["venue"])
        )


async def hosted_with_passes(events: Collection[BracketEvents], db: AsyncSession) -> set[uuid.UUID]:
    """The event_ids of the hosted events that have passes, so can't be deleted."""

    with_passes = await db.scalars(
        select(EventPassTiers.event_id)
        .join(Events, Events.id == EventPassTiers.event_id)
        .where(Events.id.in_([event.event_id for event in events]))
        .where(Events.hosting == "hosted")
    )
    return set(with_passes)


async def delete_events(events: Collection[BracketEvents], db: AsyncSession) -> None:
    """
    Deletes hosted events, brackets included. Of a listed LAN, only the bracket goes: the listing
    stays. Postgres refuses to delete an event with ledger entries or passes, so check first
    (hosted_with_passes). The caller has locked them.
    """

    hosted = (
        select(Events.id)
        .where(Events.id.in_([event.event_id for event in events]))
        .where(Events.hosting == "hosted")
        .scalar_subquery()
    )
    await db.execute(delete(LanEvents).where(LanEvents.event_id.in_(hosted)))
    await db.execute(delete(Events).where(Events.id.in_(hosted)))
    await db.execute(
        delete(BracketEvents).where(BracketEvents.id.in_([event.id for event in events]))
    )
    await db.flush()
