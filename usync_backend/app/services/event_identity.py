import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Literal, NamedTuple, TypedDict, Unpack

from sqlalchemy import ColumnElement, NotNullable, Select, and_, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.core.errors import InvalidFields
from app.core.turns import take_turn_on
from app.models.brackets import BracketEvents
from app.models.games import Games
from app.models.host_data import (
    Events,
    EventType,
    Hosting,
    LanEvents,
    LeagueEvents,
    LeagueParentEvents,
    PrizeBasis,
    TournamentEvents,
)
from app.models.pass_orders import EventPassTiers, PassOrders, PassPools
from app.services import proof_pictures
from app.services.event_dates import check_starts_by_end_date
from app.services.event_files import EventFiles
from app.services.event_images import EventFile, own_files
from app.services.event_paths import candidate_paths
from app.services.lan_address import LanAddress, pin_is_approximate, set_free_text

# An event with a bracket is two rows: `events` is its identity and holds the facts every event
# has, and `bracket_events` holds what running the bracket needs (ADR 0002). Creating, locking,
# converting, changing the shared facts of, and deleting the two together all go through here. So does
# giving any listing an owner, or taking it away.
#
# Until the next migration drops them, bracket_events and the listing tables also have their old
# columns for the shared facts. The models leave those out, as nothing reads or writes them.
#
# A listed LAN's bracket has the LAN's own event, which stays when the bracket
# is deleted.
#
# Lock order, everywhere: events, then bracket_events, then anything else (wallets last).


@dataclass(frozen=True, kw_only=True)
class NewEventFacts:
    """The shared facts a new hosted event starts with."""

    # A published draft's, or a new one.
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    owner_id: uuid.UUID  # The account of its host profile.
    host_profile_id: uuid.UUID
    event_type: EventType
    name: str
    game_id: int
    starts_at: datetime
    team_size: int
    description: str = ""
    venue: str = ""
    address: LanAddress | None = None  # A LAN's, instead of its venue as free text.


@dataclass(frozen=True, kw_only=True)
class NewListedFacts:
    """What a new listed event starts with, named as the columns of `events`."""

    id: uuid.UUID
    # None for one uSync staff post, until someone claims it.
    user_id: uuid.UUID | None = None
    host_profile_id: uuid.UUID | None = None
    event_type: Literal["lan", "tournament", "league"]
    name: str
    external_url: str
    starts_at: datetime | None  # Only a league can have none.
    entry_fee_cents: int | None  # Per player. None if nobody knows it.
    prize_cents: int | None
    prize_basis: PrizeBasis | None
    description: str
    game_id: int | None = None  # Only a convention has none.
    team_size: int | None = None
    end_date: date | None = None  # The last day, in its timezone.
    timezone: str | None = None
    # Only uSync staff set the rest.
    details: list[str] = field(default_factory=list)
    fee_details: list[str] = field(default_factory=list)
    verified: bool = False
    seo_title: str | None = None
    seo_description: str | None = None


def team_size_label(team_size: int) -> str:
    return f"{team_size}v{team_size}"


def team_size_of(event: Events) -> str | None:
    """An event's team size as its label, None for one that doesn't say."""

    return team_size_label(event.team_size) if event.team_size else None


class SharedFacts(TypedDict, total=False):
    """The shared facts of an event with a bracket that can change."""

    name: str
    description: str
    starts_at: datetime
    venue: str


@dataclass(frozen=True)
class EventAndBracket:
    """
    A whole event, listed or hosted.

    ::param bracket None for a listed event, unless it's a LAN with a bracket
    """

    event: Events
    bracket: BracketEvents | None

    @property
    def public_id(self) -> str:
        """The id its API responses and notifications give: its bracket's, or else its own."""

        return str(self.event.id) if self.bracket is None else self.bracket.public_id

    @property
    def name(self) -> str:
        if self.event.name is None:
            raise ValueError(f"Event {self.event.id} has no name")
        return self.event.name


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


def path_of(event: Events) -> str:
    if event.path is None:
        raise ValueError(f"Event {event.id} has no path")
    return event.path


class PublishedEventView(TypedDict):
    id: uuid.UUID
    hosting: Hosting
    path: str


def published_view(event: Events) -> PublishedEventView:
    """What posting an event answers with."""

    if event.hosting is None:
        raise ValueError(f"Event {event.id} was published with no hosting")
    return {"id": event.id, "hosting": event.hosting, "path": path_of(event)}


class PlaceView(TypedDict):
    """Where an event with a bracket is held, as anyone may see it."""

    venue: str
    # Null without a pin, as for every online event.
    lat: float | None
    long: float | None
    pinIsApproximate: bool


async def places_of(
    brackets: Collection[BracketEvents], db: AsyncSession
) -> dict[uuid.UUID, PlaceView]:
    """
    { bracket id: place }. A LAN's venue is its location; other events keep theirs on the bracket.
    """

    lan_ids = [bracket.event_id for bracket in brackets if bracket.event.event_type == "lan"]
    lans: dict[uuid.UUID, PlaceView] = {}
    if lan_ids:
        rows = await db.scalars(select(LanEvents).where(LanEvents.event_id.in_(lan_ids)))
        lans = {
            lan.event_id: {
                "venue": lan.location,
                "lat": lan.lat,
                "long": lan.long,
                "pinIsApproximate": pin_is_approximate(lan),
            }
            for lan in rows
        }
    return {
        bracket.id: lans.get(
            bracket.event_id,
            {"venue": bracket.venue, "lat": None, "long": None, "pinIsApproximate": False},
        )
        for bracket in brackets
    }


async def add_hosted_event(bracket: BracketEvents, facts: NewEventFacts, db: AsyncSession) -> None:
    """
    Adds a new hosted event: its `events` row with a path of its own, a LAN's venue, and its
    bracket_events row. Flushes; the caller commits. If another event with the same name is being
    created right now, this waits to see whether that one takes the path.

    ::param bracket the new row, without its event or venue, not yet added to the session
    """

    values = {
        "id": facts.id,
        "user_id": facts.owner_id,
        "hosting": "hosted",
        "event_type": facts.event_type,
        "name": facts.name,
        "host_profile_id": facts.host_profile_id,
        "game_id": facts.game_id,
        "starts_at": facts.starts_at,
        "team_size": facts.team_size,
        "description": facts.description,
        "timezone": facts.address.timezone if facts.address else None,
    }
    await _add_at_free_path(values, facts, db)
    if facts.address:
        db.add(facts.address.new_lan(facts.id))
    elif facts.event_type == "lan":
        db.add(LanEvents(event_id=facts.id, location=facts.venue))
    else:
        bracket.venue = facts.venue
    bracket.event_id = facts.id
    bracket.event = await db.get_one(Events, facts.id)
    db.add(bracket)
    await db.flush()


async def add_listed_event(facts: NewListedFacts, db: AsyncSession) -> Events:
    """
    Adds a new listed event's `events` row, with a path of its own. The caller adds the row of the
    event's type, and commits. Waits on a name clash as add_hosted_event does.
    """

    await _add_at_free_path({**asdict(facts), "hosting": "listed"}, facts, db)
    return await db.get_one(Events, facts.id)


async def convert_to_hosted(
    bracket: BracketEvents,
    event: Events,
    db: AsyncSession,
    *,
    host_profile_id: uuid.UUID,
    team_size: int,
) -> None:
    """
    Makes a listed event hosted, with this bracket. What only a listed event has goes, and the rest
    stays: its id, path, name, description, dates, game, place, images and SEO text. A blank
    description becomes the listing's details, which a hosted event's page doesn't show. Flushes;
    the caller has locked the event, and commits.

    ::param bracket the new row, without its event, not yet added to the session
    """

    # First, as Postgres refuses to make a tournament hosted while it has listed match settings.
    await db.execute(delete(TournamentEvents).where(TournamentEvents.event_id == event.id))
    event.hosting = "hosted"
    event.host_profile_id = host_profile_id
    event.team_size = team_size
    event.external_url = None
    event.entry_fee_cents = None
    event.prize_cents = None
    event.prize_basis = None
    event.fee_details = []
    if not event.description.strip():
        event.description = "\n".join(event.details)
    bracket.event_id = event.id
    bracket.event = event
    db.add(bracket)
    await db.flush()


async def _add_at_free_path(
    values: dict[str, object],
    facts: NewEventFacts | NewListedFacts,
    db: AsyncSession,
) -> None:
    taken: Collection[str] = ()
    # Only a league shares its game's URLs with league parents.
    if facts.event_type == "league" and facts.game_id is not None:
        taken = await _league_parent_paths(facts.game_id, db)
    for path in candidate_paths(facts.name, facts.event_type):
        if path in taken:
            continue
        # A clash inserts nothing rather than failing, which would undo the whole transaction.
        added = await db.scalar(
            insert(Events).values(**values, path=path).on_conflict_do_nothing().returning(Events.id)
        )
        if added is not None:
            return


async def add_listed_lan_bracket(
    bracket: BracketEvents, event: Events, db: AsyncSession, *, starts_at: datetime, team_size: int
) -> None:
    """
    Adds a listed LAN's bracket, on the LAN's own event, which takes the bracket's start time and
    team size. Refused if the bracket starts after the LAN's last day.
    Flushes; the caller commits.

    ::param bracket the new row, without its event, not yet added to the session
    ::param event the LAN's, locked by the caller
    """

    if event.name is None or event.game_id is None:
        raise ValueError(f"Event {event.id} has no name or game, so it can't have a bracket")
    check_starts_by_end_date(event, starts_at)
    event.starts_at = starts_at
    event.team_size = team_size
    bracket.event_id = event.id
    bracket.event = event
    db.add(bracket)
    await db.flush()


async def league_paths(game: str, db: AsyncSession) -> set[str]:
    """
    The paths a new league parent, or a league moving to the game, can't have: those of the game's leagues, listed or hosted, and of
    its league parents. All in lower case, with a leading slash.

    ::param game one of uSync's games, by its name
    """

    game_id = (await db.scalars(select(Games.id).where(Games.name == game))).one()
    leagues = await db.scalars(
        select(NotNullable(Events.path)).where(
            Events.event_type == "league", Events.game_id == game_id
        )
    )
    return {path.lower() for path in leagues} | await _league_parent_paths(game_id, db)


async def require_league_path_free(
    path: str, game: str, moving: Literal["league", "league parent"], db: AsyncSession
) -> None:
    """
    Refuses moving a league or league parent to a game where its URL is taken. A league's URL has
    its game in it, so its path only has to be free there.

    ::param game the one it moves to, by its name
    """

    if f"/{path.strip('/').lower()}" in await league_paths(game, db):
        raise league_path_taken(moving)


def league_path_taken(moving: Literal["league", "league parent"]) -> InvalidFields:
    return InvalidFields.one(
        "game", f"Another league in this game already has this {moving}'s URL."
    )


async def _league_parent_paths(game_id: int, db: AsyncSession) -> set[str]:
    paths = await db.scalars(
        select(LeagueParentEvents.path)
        .join(Games, Games.name == LeagueParentEvents.game)
        .where(Games.id == game_id)
    )
    # Some are stored without their leading slash.
    return {f"/{path.strip('/').lower()}" for path in paths}


def _has_id(event_id: str, *, by_listed_bracket: bool = True) -> ColumnElement[bool]:
    """
    ::param event_id the event's own id, or its bracket's public id
    ::param by_listed_bracket whether a listed LAN is also found by its bracket's public id
    """

    try:
        return Events.id == uuid.UUID(event_id)
    except ValueError:
        bracket_event = select(BracketEvents.event_id).where(BracketEvents.public_id == event_id)
        is_event = Events.id == bracket_event.scalar_subquery()
        return is_event if by_listed_bracket else and_(is_event, Events.hosting == "hosted")


async def find_event(event_id: str, db: AsyncSession) -> EventAndBracket | None:
    """lock_event without locking it, for a read."""

    found = (
        await db.execute(
            select(Events, BracketEvents)
            .outerjoin(BracketEvents, BracketEvents.event_id == Events.id)
            .where(_has_id(event_id), Events.hosting.is_not(None))
            # A bracket's own join to its event would leave out events with no bracket.
            .options(contains_eager(BracketEvents.event))
        )
    ).first()
    return EventAndBracket(found[0], found[1]) if found else None


async def with_brackets(events: Sequence[Events], db: AsyncSession) -> list[EventAndBracket]:
    """The events, already loaded, each with its bracket if it has one, in the same order."""

    brackets = await db.scalars(
        select(BracketEvents).where(BracketEvents.event_id.in_([event.id for event in events]))
    )
    return _matched(events, brackets)


def _matched(events: Iterable[Events], brackets: Iterable[BracketEvents]) -> list[EventAndBracket]:
    bracket_of_event = {bracket.event_id: bracket for bracket in brackets}
    return [EventAndBracket(event, bracket_of_event.get(event.id)) for event in events]


async def lock_event(
    event_id: str, db: AsyncSession, *, by_listed_bracket: bool = True
) -> EventAndBracket | None:
    """
    Locks one event, listed or hosted, with its bracket, for the rest of the transaction. None if
    there's no such event; listed platforms and league parents aren't events.

    ::param event_id its own id, or its bracket's public id
    ::param by_listed_bracket whether a listed LAN is also found by its bracket's public id
    """

    found = await lock_whole_events(_has_id(event_id, by_listed_bracket=by_listed_bracket), db)
    return found[0] if found else None


async def lock_whole_events(
    condition: ColumnElement[bool], db: AsyncSession
) -> list[EventAndBracket]:
    """
    Locks every matching row of `events`, each with its bracket if it has one, in lock_events'
    order, for the rest of the transaction. Listed platforms and league parents are locked too, but
    aren't events, so they're not returned.
    """

    return [
        target for target in await _lock_rows(condition, db) if target.event.hosting is not None
    ]


async def lock_listings(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, EventAndBracket]:
    """
    lock_whole_events for what can be claimed, which returns listed platforms and league parents
    too. They have no bracket, and their name is in their own table. By their ids, without any that
    are gone. An event that became hosted since is still returned.
    """

    return {target.event.id: target for target in await _lock_rows(Events.id.in_(event_ids), db)}


async def _lock_rows(condition: ColumnElement[bool], db: AsyncSession) -> list[EventAndBracket]:
    rows = list(
        await db.scalars(
            select(Events)
            .where(condition)
            .order_by(Events.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    )
    brackets = await db.scalars(
        select(BracketEvents)
        .where(BracketEvents.event_id.in_([event.id for event in rows]))
        .order_by(BracketEvents.event_id)
        .with_for_update(of=BracketEvents)
        .execution_options(populate_existing=True)
    )
    return _matched(rows, brackets)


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
    # key_share, so it doesn't hold up new rows that point at the event, whose foreign key check
    # locks it too. Placing a pass order does wait, so that it sees a cancel.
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
    Changes an event's shared facts. The caller has locked it. Refused if it would start after its
    end date, or for the venue of a LAN that has an address.
    """

    if "starts_at" in facts:
        check_starts_by_end_date(event.event, facts["starts_at"])
    on_event = {fact: value for fact, value in facts.items() if fact != "venue"}
    if on_event:
        await db.execute(update(Events).where(Events.id == event.event_id).values(on_event))
    if "venue" not in facts:
        return
    if event.event.event_type == "lan":
        lan = await db.get_one(LanEvents, event.event_id, populate_existing=True)
        set_free_text(lan, facts["venue"])
    else:
        event.venue = facts["venue"]


async def delete_events(event_ids: Collection[uuid.UUID], db: AsyncSession) -> EventFiles:
    """
    Deletes events, listed or hosted, with everything in them: their brackets, pass tiers, shared
    pass capacity and pass orders. Or League Parents without divisions. Postgres refuses to delete one with ledger entries, but not one
    whose passes were paid for, so check that first. The caller has locked them, and commits.

    ::return their stored files, for event_files.delete_event_files once that's committed
    """

    proofs = await proof_pictures.of_events(event_ids, db)
    # Orders, tiers, then pools: the order releasing a pass order locks them in.
    for table in (PassOrders, EventPassTiers, PassPools, LanEvents, LeagueEvents):
        await db.execute(delete(table).where(table.event_id.in_(event_ids)))
    images: list[EventFile] = []
    # A League Parent has its images on its own row.
    for with_images in (LeagueParentEvents, Events):
        deleted = await db.execute(
            delete(with_images)
            .where(with_images.id.in_(event_ids))
            .returning(with_images.id, with_images.banner_img, with_images.header_img)
        )
        for event_id, banner, header in deleted.tuples():
            images += own_files(event_id, [banner, header])
    return EventFiles(images, proofs)


@dataclass(frozen=True, kw_only=True)
class ClaimedOwner:
    """
    Who an approved Event Claim makes the owner of a listing.

    ::param host_profile_id one of the account's own. None, like `claim_id`, only for a division of a
        League Parent whose owner was set by hand, before uSync staff reviewed claims on the site
    """

    account_id: uuid.UUID
    host_profile_id: uuid.UUID | None
    claim_id: uuid.UUID | None


async def hold_owner(listing_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Keeps others from giving the listing an owner or undoing that, and divisions from joining it if
    it's a League Parent, until the transaction ends. Call it before locking anything else: a
    division's new owner has to be known before their account can be locked, which comes before any
    event.
    """

    await take_turn_on("changing who owns a listing", listing_id, db)


async def give_owner(listings: Collection[Events], owner: ClaimedOwner, db: AsyncSession) -> None:
    """
    Gives listings to a host, and shows them as its host. The caller has locked the account and then
    the listings, and checked that nobody else owns them.
    """

    for listing in listings:
        listing.user_id = owner.account_id
        listing.host_profile_id = owner.host_profile_id
        listing.approved_claim_id = owner.claim_id
    await db.flush()
    for listing in listings:
        # It follows the host, but is only worked out when the row is loaded.
        await db.refresh(listing, ["is_verified"])


async def remove_owner(event_ids: Collection[uuid.UUID], db: AsyncSession) -> None:
    """Leaves listings up with no owner and no host. The caller has locked them."""

    await _without_owner(Events.id.in_(event_ids), db)


async def remove_owner_of_own_table_listings(
    account_id: uuid.UUID, profile_id: uuid.UUID, db: AsyncSession
) -> None:
    """
    remove_owner for the account's listed platforms and league parents that show this profile of it,
    which is about to be deleted, as their host. The caller has locked them.
    """

    await _without_owner(
        and_(
            Events.hosting.is_(None),
            Events.user_id == account_id,
            Events.host_profile_id == profile_id,
        ),
        db,
    )


async def _without_owner(condition: ColumnElement[bool], db: AsyncSession) -> None:
    await db.execute(
        update(Events)
        .where(condition)
        .values(user_id=None, host_profile_id=None, approved_claim_id=None)
    )


async def delete_brackets(bracket_ids: Collection[uuid.UUID], db: AsyncSession) -> None:
    """
    Deletes the brackets of listed LANs, whose listings stay. The caller has
    locked them.
    """

    await db.execute(delete(BracketEvents).where(BracketEvents.id.in_(bracket_ids)))
