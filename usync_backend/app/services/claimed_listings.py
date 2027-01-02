import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.games import Games
from app.models.host_data import Events, LeagueParentEvents, ListedEvent, WagerEvents, XpEvents
from app.models.users import UsersParent
from app.schemas.event_drafts import DraftEventType
from app.services.event_identity import EventAndBracket, with_brackets
from app.services.event_images import EventImage, loses_header_unverified, own_images
from app.services.event_page_paths import own_event_page_path, platform_page_path
from app.services.listing_values import type_in_form

# What an Event Claim can be for, read the same way whichever tables it's in: a listed event, a listed
# platform or a League Parent.

ClaimedKind = Literal[DraftEventType, "league_parent", "wager", "head_to_head"]


@dataclass(frozen=True)
class ClaimedListing:
    """
    ::param target for event_permissions. Its `name` only works for an event, so use this one's
    ::param path its page's on the site. None for an event that's hosted by now, whose claims can't be
        approved
    ::param own_images what it has instead of uSync's defaults, shown or not (event_images.own_images)
    ::param shows_own_header whether it would show uSync's header instead if it weren't verified
    """

    target: EventAndBracket
    kind: ClaimedKind
    name: str
    path: str | None
    is_verified: bool
    own_images: Mapping[EventImage, str]
    shows_own_header: bool

    @property
    def event(self) -> Events:
        return self.target.event

    @property
    def owner_can_change_it(self) -> bool:
        """Platforms and League Parents are only changed by uSync, even once they have an owner."""

        return self.event.hosting is not None

    def loses_badge_with(self, host: UsersParent) -> bool:
        """Whether showing this account's profile as its host costs it the Verified badge it has."""

        return self.is_verified and not host.verified


async def claimed_listings(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, ClaimedListing]:
    """The listings by their ids, without any that don't exist."""

    rows = (
        await db.execute(
            select(Events, Games.name)
            .outerjoin(Games, Games.id == Events.game_id)
            .where(Events.id.in_(event_ids))
        )
    ).tuples()
    games = {event: game for event, game in rows}
    platforms = await _platforms([event.id for event in games if event.hosting is None], db)
    return {
        target.event.id: _platform(target, platforms[target.event.id])
        if target.event.hosting is None
        else _event(target, games[target.event])
        for target in await with_brackets(list(games), db)
    }


def _event(target: EventAndBracket, game: str | None) -> ClaimedListing:
    event = target.event
    return ClaimedListing(
        target=target,
        kind=type_in_form(event),
        name=target.name,
        path=own_event_page_path(event, game=game) if event.hosting == "listed" else None,
        is_verified=event.is_verified,
        own_images=own_images(event),
        shows_own_header=loses_header_unverified(event),
    )


def _platform(target: EventAndBracket, listing: ListedEvent) -> ClaimedListing:
    return ClaimedListing(
        target=target,
        kind=_kind(listing),
        name=listing.name,
        path=platform_page_path(listing),
        is_verified=listing.is_verified,
        own_images=own_images(listing),
        # Theirs shows whether or not they're verified.
        shows_own_header=False,
    )


def _kind(listing: ListedEvent) -> ClaimedKind:
    if isinstance(listing, LeagueParentEvents):
        return "league_parent"
    return "wager" if isinstance(listing, WagerEvents) else "head_to_head"


async def _platforms(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, ListedEvent]:
    found: dict[uuid.UUID, ListedEvent] = {}
    if not event_ids:
        return found
    for parent in await db.scalars(
        select(LeagueParentEvents).where(LeagueParentEvents.id.in_(event_ids))
    ):
        found[parent.id] = parent
    for wager in await db.scalars(select(WagerEvents).where(WagerEvents.event_id.in_(event_ids))):
        found[wager.event_id] = wager
    for xp in await db.scalars(select(XpEvents).where(XpEvents.event_id.in_(event_ids))):
        found[xp.event_id] = xp
    return found
