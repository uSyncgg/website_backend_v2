from collections import defaultdict
from collections.abc import Sequence
from typing import Literal, overload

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
from app.schemas.events import LansOut, LeagueParentsOut, LeaguesOut, WagersOut, XpsOut
from app.services import GAMES
from app.services.listed_lans import lan_page, listed_lan_at, listed_lans, listed_lans_of

type EventUnion = LansOut | LeagueEvents | WagerEvents | XpEvents
type EventOut = LansOut | LeaguesOut | WagersOut | XpsOut
type ListedEventView = ListedEvent | EventOut | LeagueParentsOut

type EventTable = type[LeagueEvents | WagerEvents | XpEvents]

EVENT_TYPE_LOOKUP: dict[str, EventTable] = {
    "leagues": LeagueEvents,
    "wagers": WagerEvents,
    "head-to-head": XpEvents,
}

EVENT_TYPE_STRING_LOOKUP = {
    "leagues": "league_events",
    "wagers": "wager_events",
    "lans": "lan_events",
    "head-to-head": "xp_events",
}

TABLE_NAME_LOOKUP: dict[str, type[ListedEvent]] = {
    "league_parent_events": LeagueParentEvents,
    "league_events": LeagueEvents,
    "wager_events": WagerEvents,
    "xp_events": XpEvents,
}

OUT_SCHEMA_LOOKUP: dict[type[Base], type[LeaguesOut] | type[WagersOut] | type[XpsOut]] = {
    LeagueEvents: LeaguesOut,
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


def league_nesting(
    leagues: Sequence[LeagueEvents], league_parents: Sequence[LeagueParentEvents]
) -> Sequence[LeagueEvents | LeagueParentsOut]:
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
        LeagueParentsOut(
            name=parent.name,
            banner_img=parent.banner_img,
            header_img=parent.header_img,
            verified=parent.verified,
            path=parent.path,
            game=parent.game,
            leagues=[LeaguesOut.model_validate(league) for league in grouped[parent.name]],
            is_hs=parent.is_hs,
            is_college=parent.is_college,
            seo_title=parent.seo_title,
            seo_description=parent.seo_description,
        )
        for parent in league_parents
        if parent.name in grouped
    ]

    fin_list = nested + standalone
    fin_list.sort(key=lambda item: item.verified, reverse=True)

    return fin_list


@overload
async def get_league_information(
    path: str, game: str, db: AsyncSession, parent: Literal[True] = True
) -> LeagueParentEvents | None: ...


@overload
async def get_league_information(
    path: str, game: str, db: AsyncSession, parent: Literal[False]
) -> LeagueEvents: ...


async def get_league_information(
    path: str, game: str, db: AsyncSession, parent: bool = True
) -> LeagueEvents | LeagueParentEvents | None:
    """
    Asynchronous function to get league or league parent information based on provided params.

    ::param path the string param containing the path for the event
    ::param game the string containing the game of the event
    ::param db the Asynchronous database Session
    ::param parent a bool indicating whther we are looking for the parent or child information

    ::return the league parent or None if there is none, or the league (404 if there is none)
    """

    if parent is False:
        path = f"/{path}"

    table: type[LeagueEvents | LeagueParentEvents] = LeagueParentEvents if parent else LeagueEvents

    query: Select[tuple[LeagueEvents | LeagueParentEvents]] = select(table)
    stmt = query.where(table.path == path, table.game == game, table.status != "pending")

    result = await db.execute(stmt)
    event = result.scalars().first()

    if event is None and parent is False:
        raise HTTPException(status_code=404, detail=f"Event not found: {path}")

    return event


async def get_lan_information(path: str, db: AsyncSession) -> LansOut:
    """
    Asynchronous function to get lan information based on provided params.

    ::param path the string containing the path of the lan
    ::param db the Asynchronous database Session

    ::return the listed lan (404 if there is none)
    """

    lan = await listed_lan_at(path, db)

    if lan is None:
        raise HTTPException(status_code=404, detail=f"Event not found: /{path}")

    return lan_page(lan)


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
        lans = await db.scalars(listed_lans_of(game).where(Events.path == f"/{path}"))
        lan = lans.first()
        if lan is None:
            raise HTTPException(status_code=404, detail=f"Event not found: /{path}")
        return lan_page(lan)

    event_class = EVENT_TYPE_LOOKUP.get(event_type)
    path = f"/{path}"

    if event_class is None:
        raise HTTPException(status_code=404, detail=f"Unknown event type: {event_type}")

    query: Select[tuple[LeagueEvents | WagerEvents | XpEvents]] = select(event_class)
    stmt = query.where(event_class.path == path, event_class.game == game)

    result = await db.execute(stmt)
    event = result.scalars().first()

    if event is None:
        raise HTTPException(status_code=404, detail=f"Event not found: {path}")

    return event


async def get_league_parents(game: str, db: AsyncSession) -> Sequence[LeagueParentEvents]:
    """
    Asynchronous function to get league parents for a game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return a sequnce containing all league parents for a game validated by LeagueParentEvents
    """

    stmt = (
        select(LeagueParentEvents)
        .where(LeagueParentEvents.status != "pending", LeagueParentEvents.game == game)
        .order_by(LeagueParentEvents.verified.desc())
    )

    result = await db.execute(stmt)
    return result.scalars().all()


async def get_league_children(game: str, parent: str, db: AsyncSession) -> Sequence[LeagueEvents]:
    """
    Asynchronous function to get all league children based on a parent.

    ::param game the string containing the game
    ::param parent the string containing the parent
    ::param db the Asynchronous database Session

    ::return a sequence containing league events validated by the LeagueEvents schema
    """

    stmt = select(LeagueEvents).where(
        LeagueEvents.status != "pending", LeagueEvents.game == game, LeagueEvents.group == parent
    )

    result = await db.execute(stmt)
    events = result.scalars().all()

    if len(events) == 0:
        raise HTTPException(status_code=404, detail=f"Parent does not exist: {parent}")

    return events


async def get_leagues(game: str, db: AsyncSession) -> Sequence[LeagueEvents]:
    """
    Asynchronous function to get all league events based on the game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return all league events validated by the LeagueEvents schema
    """

    stmt = (
        select(LeagueEvents)
        .where(LeagueEvents.status != "pending", LeagueEvents.game == game)
        .order_by(LeagueEvents.verified.desc())
    )

    result = await db.execute(stmt)
    return result.scalars().all()


async def get_lans(game: str, db: AsyncSession) -> Sequence[LansOut]:
    """
    Asynchronous function to get all lans based on the game.

    ::param game the string containing the game
    ::param db the Asynchronous database Session

    ::return the game's listed lans, or the conventions
    """

    return await _current_lans(listed_lans_of(game), db)


async def _current_lans(lans: Select[tuple[LanEvents]], db: AsyncSession) -> Sequence[LansOut]:
    """The ones that aren't archived, verified first."""

    rows = await db.scalars(lans.where(Events.archived.is_(False)).order_by(Events.verified.desc()))
    return [lan_page(lan) for lan in rows]


async def get_all_lans(db: AsyncSession) -> Sequence[LansOut]:
    """
    Asynchronous function to get all non-archived lans stored in the db.

    ::param db the Asynchronous database Session

    ::return all listed lans, conventions included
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
        select(WagerEvents)
        .where(WagerEvents.status != "pending", WagerEvents.game == game)
        .order_by(WagerEvents.verified.desc())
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

    stmt = (
        select(XpEvents)
        .where(XpEvents.status != "pending", XpEvents.game == game)
        .order_by(XpEvents.verified.desc())
    )

    result = await db.execute(stmt)
    return result.scalars().all()


def _without_parents(
    events: Sequence[ListedEvent], parent_names: set[str]
) -> Sequence[ListedEvent]:
    """
    Drop the leagues whose parent is already listed.
    """

    return [
        event
        for event in events
        if not (isinstance(event, LeagueEvents) and event.group in parent_names)
    ]


async def _verified_lans(lans: Select[tuple[LanEvents]], db: AsyncSession) -> Sequence[LansOut]:
    rows = await db.scalars(lans.where(Events.verified.is_(True)))
    return [lan_page(lan) for lan in rows]


async def _build_verified_event(db: AsyncSession, game: str) -> VerifiedEvents:
    """
    Asynchronous function to build all verified events based on the game.

    ::param db the Asynchronous database Session
    ::param game the string containing the game

    ::return a dictionary where the key is the table name and the value are the verified events from that table
    """

    verified_events: VerifiedEvents = {}
    parent_names: set[str] = set()

    for table_name in [
        "league_parent_events",
        "league_events",
        "wager_events",
        "xp_events",
    ]:
        table = TABLE_NAME_LOOKUP[table_name]

        query: Select[tuple[ListedEvent]] = select(table)
        stmt = query.where(table.status != "pending", table.game == game, table.verified.is_(True))

        result = await db.execute(stmt)
        events = result.scalars().all()

        if table_name == "league_parent_events":
            parent_names.update(event.name for event in events)
        elif table_name == "league_events":
            events = _without_parents(events, parent_names)

        verified_events[table_name] = events

    verified_events["lan_events"] = await _verified_lans(listed_lans_of(game), db)

    return verified_events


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


async def _query_table(db: AsyncSession, table_name: str) -> Sequence[ListedEvent]:
    table = TABLE_NAME_LOOKUP[table_name]

    query: Select[tuple[ListedEvent]] = select(table)
    stmt = query.where(table.status != "pending", table.verified.is_(True))

    result = await db.execute(stmt)
    return result.scalars().all()


async def _build_verified_event_type(db: AsyncSession, table_name: str) -> VerifiedEvents:
    """
    Asynchronous function to build all verified events based on the event type.

    ::param db the Asynchronous database Session
    ::param table_name the string containing the table name

    ::return a dictionary where the key is the table name and the value are the verified events from that table
    """

    if table_name == "lan_events":
        return {table_name: await _verified_lans(listed_lans(), db)}

    verified_events: VerifiedEvents = {}
    parent_names: set[str] = set()

    if table_name == "league_events":
        parent_events = await _query_table(db, "league_parent_events")
        parent_names.update(event.name for event in parent_events)

        events = await _query_table(db, table_name)
        events = _without_parents(events, parent_names)
    else:
        events = await _query_table(db, table_name)

    verified_events[table_name] = events

    return verified_events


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
