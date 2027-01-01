import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict
from app.models.event_claims import EventClaims
from app.models.host_data import Events, LeagueEvents, LeagueParentEvents
from app.services import event_lifecycle as lifecycle
from app.services.claimed_listings import ClaimedListing, claimed_listings
from app.services.listed_leagues import listed_leagues

# The League Divisions that come with an Event Claim on their League Parent (GLOSSARY.md).


@dataclass(frozen=True)
class ClaimedDivision:
    """
    ::param has_owner whether it stays its owner's, whoever gets the parent
    ::param claimant_ids the accounts with a claim waiting on the division itself
    """

    listing: ClaimedListing
    has_owner: bool
    claimant_ids: frozenset[uuid.UUID]


@dataclass(frozen=True)
class PickedDivisions:
    """Which of a parent's divisions without an owner staff give away, out of all they were shown."""

    included: Sequence[uuid.UUID] = ()
    left_out: Sequence[uuid.UUID] = ()

    @property
    def shown(self) -> Sequence[uuid.UUID]:
        return [*self.included, *self.left_out]


async def divisions_of(
    parent_ids: Collection[uuid.UUID], db: AsyncSession
) -> Mapping[uuid.UUID, Sequence[ClaimedDivision]]:
    """
    Each parent's listed divisions by name, Past Events too. Without cancelled ones, which can't be
    claimed.

    ::param parent_ids ids of anything that can be claimed. What isn't a League Parent has none
    """

    rows = await db.execute(
        listed_leagues()
        .join(LeagueParentEvents, LeagueParentEvents.name == LeagueEvents.group)
        .where(LeagueParentEvents.id.in_(parent_ids))
        .order_by(Events.name, Events.id)
        .add_columns(LeagueParentEvents.id)
    )
    parent_of = {
        league.event_id: parent_id
        for league, parent_id in rows.tuples()
        if not lifecycle.is_cancelled(league.event)
    }
    listings = await claimed_listings(parent_of, db)
    claimants = await _claimants_waiting_on(parent_of, db)
    divisions: dict[uuid.UUID, list[ClaimedDivision]] = defaultdict(list)
    for event_id, parent_id in parent_of.items():
        listing = listings[event_id]
        divisions[parent_id].append(
            ClaimedDivision(
                listing=listing,
                has_owner=listing.event.user_id is not None,
                claimant_ids=frozenset(claimants[event_id]),
            )
        )
    return divisions


async def _claimants_waiting_on(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> Mapping[uuid.UUID, set[uuid.UUID]]:
    claims = await db.execute(
        select(EventClaims.event_id, EventClaims.account_id).where(
            EventClaims.event_id.in_(event_ids), EventClaims.status == "pending"
        )
    )
    claimants: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for event_id, account_id in claims.tuples():
        claimants[event_id].add(account_id)
    return claimants


async def require_unchanged(
    parent_id: uuid.UUID, picked: PickedDivisions, db: AsyncSession
) -> list[Events]:
    """
    Refused unless staff were shown exactly the divisions that have no owner now. No league can join
    the parent after this, until the transaction ends. The caller has locked the parent and
    `picked.shown` together (event_identity.lock_listings).

    ::param parent_id the claimed listing. One that isn't a League Parent has no divisions to pick
    ::return the included ones
    """

    # After the listings: editing a league locks the league and then the parent it joins.
    await db.execute(
        select(LeagueParentEvents.id).where(LeagueParentEvents.id == parent_id).with_for_update()
    )
    divisions = (await divisions_of([parent_id], db)).get(parent_id, [])
    ownerless = {
        division.listing.event.id: division.listing.event
        for division in divisions
        if not division.has_owner
    }
    # As lists, so one that's both included and left out is refused too.
    if sorted(picked.shown) != sorted(ownerless):
        raise Conflict(
            "This league's divisions have changed since you opened the claim. Check them again."
        )
    return [ownerless[event_id] for event_id in picked.included]
