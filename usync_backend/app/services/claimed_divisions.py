import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import NotNullable, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict
from app.models.event_claims import EventClaims
from app.models.host_data import Events, LeagueEvents, LeagueParentEvents
from app.services import event_lifecycle as lifecycle
from app.services.account_lock import lock_account_if_any
from app.services.claimed_listings import ClaimedListing, claimed_listings
from app.services.event_identity import ClaimedOwner, hold_owner
from app.services.listed_leagues import listed_leagues
from app.services.naming import joined_names

# The League Divisions that come with an Event Claim on their League Parent (GLOSSARY.md): those it has
# when the claim is approved, those that join it later, and what of them uSync staff take back.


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
    """Which divisions staff give away with their parent, or take back, out of all they were shown."""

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
            EventClaims.event_id.in_(event_ids), EventClaims.is_waiting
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
    _require_all_shown(picked, ownerless)
    return [ownerless[event_id] for event_id in picked.included]


def _require_all_shown(picked: PickedDivisions, divisions: Collection[uuid.UUID]) -> None:
    # As lists, so one that's both included and left out is refused too.
    if sorted(picked.shown) != sorted(divisions):
        raise Conflict(
            "This league's divisions have changed since you opened the claim. Check them again."
        )


async def divisions_from(claim: EventClaims, db: AsyncSession) -> list[ClaimedListing]:
    """
    The listed divisions, by name, that the claimant owns because of this approved claim on their
    parent: given with it or joined later, cancelled ones and those that left the parent included.
    """

    ids = (
        await db.scalars(
            select(Events.id)
            .where(
                Events.approved_claim_id == claim.id,
                Events.id != claim.event_id,
                Events.hosting == "listed",
            )
            .order_by(Events.name, Events.id)
        )
    ).all()
    listings = await claimed_listings(ids, db)
    return [listings[event_id] for event_id in ids]


async def picked_from(
    claim: EventClaims, picked: PickedDivisions, db: AsyncSession
) -> list[ClaimedListing]:
    """
    Refused unless staff were shown exactly what divisions_from gives now. The caller has called
    hold_owner for the parent, so none can join it, and then locked `picked.shown` with it.

    ::return the included ones
    """

    divisions = {division.event.id: division for division in await divisions_from(claim, db)}
    _require_all_shown(picked, divisions)
    return [divisions[event_id] for event_id in picked.included]


async def require_claim_gives_nothing_else(parent_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Refuses deleting a League Parent, whose claims go with it, while a league that has left it still
    has its owner from one. The caller has locked the parent.
    """

    names = (
        await db.scalars(
            select(NotNullable(Events.name))
            .join(EventClaims, EventClaims.id == Events.approved_claim_id)
            .where(
                EventClaims.event_id == parent_id,
                EventClaims.status == "approved",
                Events.id != parent_id,
            )
            .order_by(Events.name)
            .limit(5)
        )
    ).all()
    if names:
        raise Conflict(
            f"This league parent's host also owns {joined_names(names)} through their claim on it. "
            "Undo that claim on the Claims tab first, or there would be no way to take that back."
        )


async def owner_of_new_division(
    parent_id: uuid.UUID | None, db: AsyncSession
) -> ClaimedOwner | None:
    """
    Who gets a division without an owner that joins the parent: the parent's owner, who stays so
    until the transaction ends. Call it before locking any event, and then
    claim_settling.give_new_division once the league is under it.

    ::param parent_id None if it joins none
    ::return None if nobody owns the parent, or there's no such parent
    """

    if parent_id is None:
        return None
    await hold_owner(parent_id, db)
    owner = await _owner_of(parent_id, db)
    if owner is None:
        return None
    # Deleting an account or its host profile takes the parent off it without hold_owner, but locks
    # the account first. So it's either done by now, or waits and then finds the new division.
    await lock_account_if_any(owner.account_id, db)
    return await _owner_of(parent_id, db)


async def _owner_of(parent_id: uuid.UUID, db: AsyncSession) -> ClaimedOwner | None:
    row = (
        await db.execute(
            select(Events.user_id, Events.host_profile_id, Events.approved_claim_id).where(
                Events.id == parent_id, Events.event_type == "league_parent"
            )
        )
    ).first()
    if row is None or row.user_id is None:
        return None
    return ClaimedOwner(
        account_id=row.user_id, host_profile_id=row.host_profile_id, claim_id=row.approved_claim_id
    )
