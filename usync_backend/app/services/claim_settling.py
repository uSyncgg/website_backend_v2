import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.event_claims import EventClaims
from app.models.host_data import Events, LeagueEvents
from app.models.users import UsersParent
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.claim_outcomes import CONTACT_USYNC, OutcomeEmail, tell_approved, tell_rejected
from app.services.claimed_listings import ClaimedListing, claimed_listings
from app.services.event_identity import ClaimedOwner, give_owner

# What becomes of the Event Claims waiting on a listing once something else settles whose it is:
# another claim is approved, or the listing is cancelled, converted to hosted, deleted or moved into
# an owned League Parent. uSync staff reviewing one claim is in claim_review.
#
# The caller has locked the listings, and commits. Then it sends the emails these return with
# claim_outcomes.send_after_commit.

_LISTING_DELETED = "This listing was deleted from uSync, so it can't be claimed."


async def approve_own_claims_on(
    divisions: Collection[Events], account_id: uuid.UUID, staff_note: str, db: AsyncSession
) -> Sequence[EventClaims]:
    """
    The owner of a League Parent may have claimed a division themselves. That claim can't wait or
    lose to another host's once the division is theirs. The caller tells them.
    """

    own = (
        await db.scalars(
            select(EventClaims)
            .where(
                EventClaims.is_waiting,
                EventClaims.account_id == account_id,
                EventClaims.event_id.in_([event.id for event in divisions]),
            )
            .order_by(EventClaims.id)
            .with_for_update()
        )
    ).all()
    for each in own:
        each.status = "approved"
        each.reviewed_at = clock.now()
        each.review_note = staff_note
    # Before looking for the claims still waiting.
    await db.flush()
    return own


async def give_new_division(
    staff_id: str, division: Events, parents_owner: ClaimedOwner, db: AsyncSession
) -> list[OutcomeEmail]:
    """
    Gives a league that nobody owns, which uSync staff just posted under a League Parent or moved into
    one, to the parent's owner, and settles the claims waiting on it. Refused if they'd give it to
    themselves.

    ::param division its new parent is saved already
    ::param parents_owner from claimed_divisions.owner_of_new_division
    ::return the emails, for claim_outcomes.send_after_commit
    """

    await permissions.require_giving_division(staff_id, parents_owner.account_id, db)
    await give_owner([division], parents_owner, db)
    parent_name = (await db.get_one(LeagueEvents, division.id)).group
    own_claims = await approve_own_claims_on(
        [division],
        parents_owner.account_id,
        f"Approved by moving it into {parent_name}, which this host owns.",
        db,
    )
    listing = (await claimed_listings([division.id], db))[division.id]
    email = (
        await db.execute(
            select(UsersParent.email).where(UsersParent.id == parents_owner.account_id)
        )
    ).scalar_one()
    return [
        *(tell_approved(claim, listing, email, db) for claim in own_claims),
        *await reject_waiting_claims(
            [division.id],
            f"uSync staff moved it into {parent_name}, which has another host on uSync. If you "
            f"think that's a mistake, {CONTACT_USYNC}.",
            db,
        ),
    ]


def reject(
    claim: EventClaims, listing: ClaimedListing, email: str, reason_for_host: str, db: AsyncSession
) -> OutcomeEmail:
    """Rejects one claim the caller has locked, and tells its host why in the app."""

    claim.status = "rejected"
    claim.reviewed_at = clock.now()
    claim.reason_for_host = reason_for_host
    return tell_rejected(claim, listing, email, db)


async def reject_waiting_claims(
    event_ids: Collection[uuid.UUID], reason_for_host: str, db: AsyncSession
) -> list[OutcomeEmail]:
    """
    Rejects every claim waiting on these listings, and tells the claimants in the app. The caller has
    locked the listings, and commits.

    ::param reason_for_host a full sentence, as each claimant reads it
    ::return the emails, for claim_outcomes.send_after_commit
    """

    return await _reject_waiting(event_ids, reason_for_host, db, page_stays=True)


async def reject_claims_on_cancelled(event_id: uuid.UUID, db: AsyncSession) -> list[OutcomeEmail]:
    """reject_waiting_claims, for an event that's being cancelled."""

    return await reject_waiting_claims([event_id], lifecycle.CANCELLED_CANT_CLAIM, db)


async def reject_claims_on_converted(event_id: uuid.UUID, db: AsyncSession) -> list[OutcomeEmail]:
    """
    reject_waiting_claims, for a listed event that's being converted to hosted. Call it before that, as
    only a listing has a page to link to here.
    """

    return await reject_waiting_claims([event_id], lifecycle.HOSTED_CANT_CLAIM, db)


async def reject_claims_on_deleted(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> list[OutcomeEmail]:
    """
    reject_waiting_claims, for listings that are about to be deleted, and their claims with them. Call
    it before that. Nothing the claimants get links to the page that's going.
    """

    return await _reject_waiting(event_ids, _LISTING_DELETED, db, page_stays=False)


async def _reject_waiting(
    event_ids: Collection[uuid.UUID], reason_for_host: str, db: AsyncSession, *, page_stays: bool
) -> list[OutcomeEmail]:
    waiting = and_(EventClaims.is_waiting, EventClaims.event_id.in_(event_ids))
    # Deleting an account locks it before its claims, so the other order could deadlock. One that's
    # deleted meanwhile takes its claims with it.
    claimants = await db.execute(
        select(UsersParent.id, UsersParent.email)
        .where(UsersParent.id.in_(select(EventClaims.account_id).where(waiting)))
        .order_by(UsersParent.id)
        .with_for_update(read=True, key_share=True)
    )
    email_of: Mapping[uuid.UUID, str] = dict(claimants.tuples().all())
    claims = (
        await db.scalars(
            select(EventClaims)
            .where(waiting, EventClaims.account_id.in_(email_of))
            .order_by(EventClaims.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    listings = await claimed_listings({claim.event_id for claim in claims}, db)
    if not page_stays:
        listings = {id: replace(listing, path=None) for id, listing in listings.items()}
    return [
        reject(claim, listings[claim.event_id], email_of[claim.account_id], reason_for_host, db)
        for claim in claims
    ]
