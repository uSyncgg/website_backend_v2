from collections import defaultdict
from collections.abc import Sequence

from fastapi import HTTPException
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import LoginClaims, VerifiedEvents, VerifiedEventsCache
from app.models.base import Base
from app.models.host_data import (
    Events,
    LanEvents,
    LeagueEvents,
    LeagueParentEvents,
    ListedEvent,
    WagerEvents,
    XpEvents,
)
from app.schemas.events import (
    LansOut,
    LeagueInformationOut,
    LeagueParentInformationOut,
    LeagueParentsOut,
    LeaguesOut,
    PlatformInformationOut,
    WagersOut,
    XpsOut,
)
from app.services import GAMES
from app.services import event_lifecycle as lifecycle
from app.services.event_images import shown_parent_images
from app.services.listed_lans import lan_or_404, lan_page, listed_lans, listed_lans_of
from app.services.listed_leagues import league_page, listed_leagues, listed_leagues_of
from app.services.page_host import page_host

type EventUnion = LansOut | LeaguesOut | PlatformInformationOut
type EventOut = LansOut | LeaguesOut | WagersOut | XpsOut
type ListedEventView = ListedEvent | EventOut | LeagueParentsOut

type EventTable = type[WagerEvents | XpEvents]

EVENT_TYPE_LOOKUP: dict[str, EventTable] = {
    "wagers": WagerEvents,
    "head-to-head": XpEvents,
}

EVENT_TYPE_STRING_LOOKUP = {
    "leagues": "league_events",
    "wagers": "wager_events",
    "lans": "lan_events",
    "head-to-head": "xp_events",
}

TABLE_NAME_LOOKUP: dict[str, EventTable] = {
    "wager_events": WagerEvents,
    "xp_events": XpEvents,
}

OUT_SCHEMA_LOOKUP: dict[type[Base], type[WagersOut] | type[XpsOut]] = {
    WagerEvents: WagersOut,
    XpEvents: XpsOut,
}


def _redact_event(event: ListedEventView) -> ListedEventView:
    """
    Return a copy of a single event with its details emptied.

    The ORM rows can be shared (the verified caches hold them across requests), so this
    never mutates them - it builds the response schema and redacts that copy instead.
    League parents carry no details of their own, only their nested leagues.

    ::param event an ORM event row or an already-built response schema

    ::return the redacted copy, or the event unchanged if it has no details
    """

    if isinstance(event, LeagueParentsOut):
        return event.model_copy(
            update={"leagues": [_redact_event(league) for league in event.leagues]}
        )

    if isinstance(event, LeaguesOut | LansOut | WagersOut | XpsOut):
        return event.model_copy(update={"details": []})

    schema = OUT_SCHEMA_LOOKUP.get(type(event))

    if schema is None:
        return event

    return schema.model_validate(event).model_copy(update={"details": []})


def withhold_details(
    payload: ListedEventView | list[ListedEventView] | dict[str, Sequence[ListedEventView]],
    claims: LoginClaims | None,
) -> ListedEventView | list[ListedEventView] | dict[str, Sequence[ListedEventView]]:
    """
    Strip event details for anonymous viewers so they never leave the backend.

    ::param payload a single event, a list of events, or a dict of event lists (the verified routes)
    ::param claims the JWT claims from optional_supabase_jwt, or None for anonymous viewers

    ::return the payload unchanged for signed-in viewers, otherwise a redacted copy
    """

    if claims is not None:
        return payload

    if isinstance(payload, dict):
        return {key: [_redact_event(event) for event in events] for key, events in payload.items()}

    if isinstance(payload, list):
        return [_redact_event(event) for event in payload]

    return _redact_event(payload)


def league_parent_page(
    parent: LeagueParentEvents, divisions: Sequence[LeaguesOut]
) -> LeagueParentsOut:
    """What the API shows of a league parent, with these of its divisions."""

    return LeagueParentsOut(
        name=parent.name,
        **shown_parent_images(parent),
        verified=parent.is_verified,
        path=parent.path,
        game=parent.game,
        leagues=list(divisions),
        is_hs=parent.is_hs,
        is_college=parent.is_college,
        seo_title=parent.seo_title,
        seo_description=parent.seo_description,
    )


def league_nesting(
    leagues: Sequence[LeaguesOut], league_parents: Sequence[LeagueParentEvents]
) -> Sequence[LeaguesOut | LeagueParentsOut]:
    """
    Modify the Sequence of leagues to have nested leagues specifically for those with matching groups.

    ::param leagues the Sequence of leagues

    ::return the updated Sequence of leagues
    """

    grouped = defaultdict(list)
    standalone = []

    for league in leagues:
        if league.group is None:
            standalone.append(league)
        else:
            grouped[league.group].append(league)

    nested = [
        league_parent_page(parent, grouped[parent.name])
        for parent in league_parents
        if parent.name in grouped
    ]

    fin_list = nested + standalone
    fin_list.sort(key=lambda item: item.verified, reverse=True)

    return fin_list


async def get_league_parent(path: str, game: str, db: AsyncSession) -> LeagueParentEvents | None:
    """
    Asynchronous function to get a league parent based on provided params.

    ::param path the string param containing the path, without its leading slash
    ::param game the string containing the game of the league parent
    ::param db the Asynchronous database Session

    ::return the league parent or None if there is none
    """

    # Older ones are stored without the leading slash.
    stmt = select(LeagueParentEvents).where(
        LeagueParentEvents.path.in_((path, f"/{path}")), LeagueParentEvents.game == game
    )

    return (await db.scalars(stmt)).first()


async def league_information_page(
    path: str, game: str, db: AsyncSession
) -> LeagueInformationOut | LeagueParentInformationOut:
    """
    The page of a league or a League Parent, whichever has this path (404 if neither does).

    ::param path the path, without its leading slash
    ::param game the name of one of uSync's games
    """

    parent = await get_league_parent(path, game, db)
    if parent:
        divisions = await get_current_divisions(game, parent.name, db)
        return LeagueParentInformationOut.model_validate(
            league_parent_page(parent, divisions or []).model_dump()
            | {"event_id": parent.id}
            | await page_host(parent.id, db)
        )
    league = await _listed_league_at(path, game, db)
    return LeagueInformationOut.model_validate(
        league_page(league).model_dump() | await page_host(league.event_id, db)
    )


async def _listed_league_at(path: str, game: str, db: AsyncSession) -> LeagueEvents:
    """
    Asynchronous function to get a listed league by its path.

    ::param path the string param containing the path for the league
    ::param game the string containing the game of the league
    ::param db the Asynchronous database Session

    ::return the listed league (404 if there is none)
    """

    league = (await db.scalars(listed_leagues_of(game).where(Events.path == f"/{path}"))).first()

    if league is None:
        raise HTTPException(status_code=404, detail=f"Event not found: /{path}")

    return league


async def get_event_by_path(event_type: str, game: str, path: str, db: AsyncSession) -> EventUnion:
    """
    Asynchronous function to get an event by its path.

    ::param event_type the string containing the event type
    ::param game the string containing the game
    ::param path the string containing the path
    ::param db the Asynchronous database Session

    ::return an event validated by its respective schema in the EventUnion
    """

    if event_type == "lans":
        return lan_page(await lan_or_404(listed_lans_of(game), path, db))

    if event_type == "leagues":
        return league_page(await _listed_league_at(path, game, db))

    event_class = EVENT_TYPE_LOOKUP.get(event_type)
    path = f"/{path}"

    if event_class is None:
        raise HTTPException(status_code=404, detail=f"Unknown event type: {event_type}")

    query: Select[tuple[WagerEvents | XpEvents]] = select(event_class)
    stmt = query.where(event_class.path == path, event_class.game == game)

    result = await db.execute(stmt)
    event = result.scalars().first()

    if event is None:
        raise HTTPException(status_code=404, detail=f"Event not found: {path}")

    return PlatformInformationOut.model_validate(
        WagersOut.model_validate(event).model_dump() | await page_host(event.event_id, db)
    )


async def get_league_parents(game: str, db: AsyncSession) -> Sequence[LeagueParentEvents]:
    """
    Asynchronous function to get league parents for a game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return a sequnce containing all league parents for a game validated by LeagueParentEvents
    """

    stmt = (
        select(LeagueParentEvents)
        .where(LeagueParentEvents.game == game)
        .order_by(LeagueParentEvents.is_verified.desc())
    )

    result = await db.execute(stmt)
    return result.scalars().all()


async def get_league_children(game: str, parent: str, db: AsyncSession) -> Sequence[LeaguesOut]:
    """
    Asynchronous function to get all league children based on a parent.

    ::param game the string containing the game
    ::param parent the string containing the parent
    ::param db the Asynchronous database Session

    ::return the league parent's divisions, without Past and Cancelled Events (404 if it never had
    any)
    """

    divisions = await get_current_divisions(game, parent, db)

    if divisions is None:
        raise HTTPException(status_code=404, detail=f"Parent does not exist: {parent}")

    return divisions


async def get_current_divisions(
    game: str, parent: str, db: AsyncSession
) -> Sequence[LeaguesOut] | None:
    """get_league_children, but None if the league parent never had any."""

    divisions = (
        (
            await db.execute(
                listed_leagues_of(game)
                .where(LeagueEvents.group == parent)
                .add_columns(lifecycle.in_listings_clause())
            )
        )
        .tuples()
        .all()
    )

    if len(divisions) == 0:
        return None

    return [league_page(league) for league, in_listings in divisions if in_listings]


async def get_leagues(game: str, db: AsyncSession) -> Sequence[LeaguesOut]:
    """
    Asynchronous function to get all league events based on the game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return the game's listed leagues, divisions included, without Past and Cancelled Events
    """

    leagues = await db.scalars(
        listed_leagues_of(game)
        .where(lifecycle.in_listings_clause())
        .order_by(Events.is_verified.desc())
    )
    return [league_page(league) for league in leagues]


async def get_lans(game: str, db: AsyncSession) -> Sequence[LansOut]:
    """
    Asynchronous function to get all lans based on the game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return the game's listed lans, or the conventions, without Past and Cancelled Events
    """

    return await _current_lans(listed_lans_of(game), db)


async def _current_lans(lans: Select[tuple[LanEvents]], db: AsyncSession) -> Sequence[LansOut]:
    """The ones that aren't Past or Cancelled Events, verified first."""

    rows = await db.scalars(
        lans.where(lifecycle.in_listings_clause()).order_by(Events.is_verified.desc())
    )
    return [lan_page(lan) for lan in rows]


async def get_all_lans(db: AsyncSession) -> Sequence[LansOut]:
    """
    Asynchronous function to get all lans in the listings.

    ::param db the Asynchronous database Session

    ::return every listed lan but Past and Cancelled Events, conventions included
    """

    return await _current_lans(listed_lans(), db)


async def get_wagers(game: str, db: AsyncSession) -> Sequence[WagerEvents]:
    """
    Asynchronous function to get all wagers based on the game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return all wager events validated by the WagerEvents schema
    """

    stmt = (
        select(WagerEvents).where(WagerEvents.game == game).order_by(WagerEvents.is_verified.desc())
    )

    result = await db.execute(stmt)
    return result.scalars().all()


async def get_xps(game: str, db: AsyncSession) -> Sequence[XpEvents]:
    """
    Asynchronous function to get all xp events based on the game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return all xp events validated by the XpEvents schema

    NOTE: XP events = Head-to-Head events
    """

    stmt = select(XpEvents).where(XpEvents.game == game).order_by(XpEvents.is_verified.desc())

    result = await db.execute(stmt)
    return result.scalars().all()


async def _verified_leagues(
    leagues: Select[tuple[LeagueEvents]], parent_names: set[str], db: AsyncSession
) -> Sequence[LeaguesOut]:
    """
    The verified ones that aren't Past or Cancelled Events, without the divisions of a league
    parent that is already listed.
    """

    rows = await db.scalars(leagues.where(Events.is_verified, lifecycle.in_listings_clause()))
    return [league_page(league) for league in rows if league.group not in parent_names]


async def _verified_lans(lans: Select[tuple[LanEvents]], db: AsyncSession) -> Sequence[LansOut]:
    rows = await db.scalars(lans.where(Events.is_verified, lifecycle.in_listings_clause()))
    return [lan_page(lan) for lan in rows]


async def _verified_parents(
    db: AsyncSession, game: str | None = None
) -> Sequence[LeagueParentsOut]:
    """_verified_rows for league parents. Unlike in a game's list of leagues, they have their id."""

    return [
        league_parent_page(parent, []).model_copy(update={"event_id": parent.id})
        for parent in await _verified_rows(LeagueParentEvents, db, game)
    ]


async def _verified_rows[Listing: ListedEvent](
    table: type[Listing], db: AsyncSession, game: str | None = None
) -> Sequence[Listing]:
    """The verified listings of a table that keeps its own facts, from every game unless given one."""

    stmt = select(table).where(table.is_verified)
    if game is not None:
        stmt = stmt.where(table.game == game)
    return (await db.scalars(stmt)).all()


async def _build_verified_event(db: AsyncSession, game: str) -> VerifiedEvents:
    """
    Asynchronous function to build all verified events based on the game.

    ::param db the Asynchronous database Session
    ::param game the string containing the game

    ::return a dictionary where the key is the table name and the value are the verified events from that table
    """

    parents = await _verified_parents(db, game)
    parent_names = {parent.name for parent in parents}

    return {
        "league_parent_events": parents,
        "league_events": await _verified_leagues(listed_leagues_of(game), parent_names, db),
        "wager_events": await _verified_rows(WagerEvents, db, game),
        "xp_events": await _verified_rows(XpEvents, db, game),
        "lan_events": await _verified_lans(listed_lans_of(game), db),
    }


async def invalidate_verified_events_cache(cache: VerifiedEventsCache, game: str) -> None:
    """
    Asynchronous function to invalidate the verified games TTL cache.

    ::param cache the TTLCache to invalidate
    ::param game the string containing the game to invalidate
    """

    cache.pop(game, None)


async def get_verified_events(
    game: str, db: AsyncSession, cache: VerifiedEventsCache
) -> VerifiedEvents:
    """
    Asynchronous function to get all verified events based on a game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session
    ::param cache the TTLCache to populate with the verified events

    ::return a dictionary where the keys are the table names and the values are sequences of validated events from that table
    """

    if (verified_events := cache.get(game)) is not None:
        return verified_events

    verified_events = await _build_verified_event(db, game)

    cache[game] = verified_events

    return verified_events


async def populate_verified_events_cache(db: AsyncSession, cache: VerifiedEventsCache) -> None:
    """
    Asynchronous function to populate the verified events cache on startup of the backend.

    ::param db the Asynchronous database Session
    ::param cache the TTLCache to populate
    """

    for game in GAMES:
        await get_verified_events(game, db, cache)


async def _build_verified_event_type(db: AsyncSession, table_name: str) -> VerifiedEvents:
    """
    Asynchronous function to build all verified events based on the event type.

    ::param db the Asynchronous database Session
    ::param table_name the string containing the table name

    ::return a dictionary where the key is the table name and the value are the verified events from that table
    """

    if table_name == "lan_events":
        return {table_name: await _verified_lans(listed_lans(), db)}

    if table_name == "league_events":
        parents = await _verified_parents(db)
        parent_names = {parent.name for parent in parents}
        return {table_name: await _verified_leagues(listed_leagues(), parent_names, db)}

    return {table_name: await _verified_rows(TABLE_NAME_LOOKUP[table_name], db)}


async def invalidate_verified_events_type_cache(
    cache: VerifiedEventsCache, table_name: str
) -> None:
    """
    Asynchronous function to invalidate the verified games TTL cache by event type.

    ::param cache the TTLCache to invalidate
    ::param table_name the string containing the table name to invalidate
    """

    cache.pop(table_name, None)


async def get_verified_events_type(
    event_type: str, db: AsyncSession, cache: VerifiedEventsCache
) -> VerifiedEvents:
    """
    Asynchronous function to get all verified events based on event type.

    ::param event_type the string containing the event_type
    ::param db the Asynchronous database Session
    ::param cache the TTLCache to populate with the verified events

    ::return a dictionary where the keys are the table names and the values are sequences of validated events from that table
    """
    table_name = EVENT_TYPE_STRING_LOOKUP[event_type]

    if (verified_events := cache.get(table_name)) is not None:
        return verified_events

    verified_events = await _build_verified_event_type(db, table_name)

    cache[table_name] = verified_events

    return verified_events


async def populate_verified_events_type_cache(db: AsyncSession, cache: VerifiedEventsCache) -> None:
    """
    Asynchronous function to populate the verified events cache on startup of the backend based on event type.

    ::param db the Asynchronous database Session
    ::param cache the TTLCache to populate
    """

    for event_type in EVENT_TYPE_STRING_LOOKUP:
        await get_verified_events_type(event_type, db, cache)
