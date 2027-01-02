import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import ColumnElement, Tuple, and_, delete, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core import clock
from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import Conflict, DomainError, NotFound
from app.models.brackets import BracketEventAdmins, BracketEvents
from app.models.event_claims import EventClaims
from app.models.host_data import Events, LanEvents
from app.models.users import Profiles, UsersParent
from app.schemas.claim_review import (
    ClaimedDivisionOut,
    ClaimedListingOut,
    ClaimsOnListingOut,
    ClaimsToReviewOut,
    ClaimToUndoOut,
    EventClaimToReviewOut,
    ListingToTakeBackOut,
)
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.account_lock import lock_account_if_any
from app.services.admin_audit import log_staff_action
from app.services.claim_outcomes import (
    CONTACT_USYNC,
    OutcomeEmail,
    send_after_commit,
    tell_approved,
    tell_rejected,
    tell_undone,
)
from app.services.claimed_divisions import (
    ClaimedDivision,
    PickedDivisions,
    divisions_from,
    divisions_of,
    picked_from,
    require_unchanged,
)
from app.services.claimed_listings import ClaimedListing, claimed_listings
from app.services.event_identity import (
    ClaimedOwner,
    give_owner,
    hold_owner,
    lock_listings,
    remove_owner,
)
from app.services.event_images import images_out
from app.services.naming import profile_summary
from app.services.paging import TimeAndId, read_page
from app.services.proof_pictures import sign_link

# uSync staff reviewing Event Claims (GLOSSARY.md). event_permissions has who may review one.
#
# Lock order: the listing's owner (event_identity.hold_owner), the claimant's account, the listings
# (a League Parent's with its divisions, all at once), the parent's own row, the other claimants'
# accounts (only against being deleted), and a claim only once its account is locked. Converting an event and deleting an account
# also take the account before the event, and deleting an account reaches its claims last.

logger = logging.getLogger(__name__)

ClaimList = Literal["waiting", "reviewed"]

_PROOF_LINK_SECONDS = 10 * 60

_CLAIM_GONE = "This claim is gone. Its account or its listing was deleted."
_LOST_TO_ANOTHER = (
    f"Another host's claim was approved. If you think that's a mistake, {CONTACT_USYNC}."
)

_LISTING_DELETED = "This listing was deleted from uSync, so it can't be claimed."


@dataclass(frozen=True)
class _Claim:
    """::param host_profile the claimant's, None if they have none any more"""

    row: EventClaims
    account: UsersParent
    host_profile: Profiles | None


# ---- the lists ----------------------------------------------------------------------------


async def claims_to_review(
    staff_id: str,
    which: ClaimList,
    db: AsyncSession,
    *,
    on_listing: uuid.UUID | None,
    cursor: str | None,
    limit: int,
) -> ClaimsToReviewOut:
    """
    A page of the claims waiting for a review, by listing, the one that has waited longest first. Or of
    the reviewed ones, the latest review first.

    ::param on_listing only the claims on this one, None for every listing's
    ::param cursor the previous page's, None for the first page
    ::param limit how many listings a page has, or how many reviewed claims
    """

    await permissions.require_staff_action(staff_id, "see_event_claims", db)
    after = TimeAndId.from_cursor(cursor) if cursor else None
    if which == "waiting":
        groups, next_cursor = await _waiting(on_listing, after, limit, db)
    else:
        groups, next_cursor = await _reviewed(on_listing, after, limit, db)
    listings = await claimed_listings({event_id for event_id, _ in groups}, db)
    actors = await permissions.actors_on_whole(
        staff_id, [listing.target for listing in listings.values()], db
    )
    # Only a waiting claim has some to pick.
    divisions = await divisions_of(listings, db) if which == "waiting" else {}
    return ClaimsToReviewOut(
        listings=[
            ClaimsOnListingOut(
                listing=_listing_view(listings[event_id]),
                claims=[
                    await _claim_view(
                        claim,
                        listings[event_id],
                        divisions.get(event_id, []),
                        actors[event_id],
                        db,
                    )
                    for claim in claims
                ],
            )
            for event_id, claims in groups
        ],
        next_cursor=next_cursor,
    )


type _Groups = Sequence[tuple[uuid.UUID, Sequence[_Claim]]]


async def _waiting(
    on_listing: uuid.UUID | None, after: TimeAndId | None, limit: int, db: AsyncSession
) -> tuple[_Groups, str | None]:
    waiting_since = func.min(EventClaims.created_at)
    query = (
        select(EventClaims.event_id, waiting_since)
        .where(_is_waiting())
        .group_by(EventClaims.event_id)
        .order_by(waiting_since, EventClaims.event_id)
    )
    if on_listing is not None:
        query = query.where(EventClaims.event_id == on_listing)
    if after is not None:
        query = query.having(tuple_(waiting_since, EventClaims.event_id) > _position(after))
    page = await read_page(query, limit, db)
    event_ids = [event_id for event_id, _ in page.rows]
    claims = await _claims(and_(_is_waiting(), EventClaims.event_id.in_(event_ids)), db)
    groups = [
        (event_id, [claim for claim in claims if claim.row.event_id == event_id])
        for event_id in event_ids
    ]
    next_cursor = TimeAndId(page.last[1], page.last[0]).cursor() if page.last else None
    return groups, next_cursor


async def _reviewed(
    on_listing: uuid.UUID | None, after: TimeAndId | None, limit: int, db: AsyncSession
) -> tuple[_Groups, str | None]:
    # Those reviewed by hand, before the site did it, can have no review time.
    reviewed_at = func.coalesce(EventClaims.reviewed_at, EventClaims.created_at)
    query = (
        select(EventClaims.id, reviewed_at)
        .where(~_is_waiting())
        .order_by(reviewed_at.desc(), EventClaims.id.desc())
    )
    if on_listing is not None:
        query = query.where(EventClaims.event_id == on_listing)
    if after is not None:
        query = query.where(tuple_(reviewed_at, EventClaims.id) < _position(after))
    page = await read_page(query, limit, db)
    claim_ids = [claim_id for claim_id, _ in page.rows]
    claims = {claim.row.id: claim for claim in await _claims(EventClaims.id.in_(claim_ids), db)}
    groups = [(claims[id].row.event_id, [claims[id]]) for id in claim_ids]
    next_cursor = TimeAndId(page.last[1], page.last[0]).cursor() if page.last else None
    return groups, next_cursor


def _position(after: TimeAndId) -> Tuple:
    return tuple_(literal(after.at), literal(after.id))


def _is_waiting() -> ColumnElement[bool]:
    return EventClaims.status == "pending"


async def _claims(condition: ColumnElement[bool], db: AsyncSession) -> list[_Claim]:
    """The claims with their claimants, the oldest first."""

    rows = await db.execute(
        select(EventClaims, UsersParent, Profiles)
        .join(UsersParent, UsersParent.id == EventClaims.account_id)
        .outerjoin(Profiles, and_(Profiles.account_id == UsersParent.id, Profiles.type == "host"))
        .where(condition)
        .order_by(EventClaims.created_at, EventClaims.id)
    )
    return [_Claim(claim, account, profile) for claim, account, profile in rows.tuples()]


def _listing_view(listing: ClaimedListing) -> ClaimedListingOut:
    return ClaimedListingOut(
        event_id=listing.event.id,
        name=listing.name,
        kind=listing.kind,
        path=listing.path,
        verified=listing.is_verified,
    )


def _division_view(division: ClaimedDivision, claim: _Claim) -> ClaimedDivisionOut:
    loses_badge = not division.has_owner and _would_lose_badge(division.listing, claim)
    return ClaimedDivisionOut(
        listing=_listing_view(division.listing),
        has_owner=division.has_owner,
        claimed_by_others=bool(division.claimant_ids - {claim.account.id}),
        loses_badge=loses_badge,
        loses_header_image=loses_badge and division.listing.shows_own_header,
    )


def _would_lose_badge(listing: ClaimedListing, claim: _Claim) -> bool:
    return listing.is_verified and not claim.account.verified


async def _claim_view(
    claim: _Claim,
    listing: ClaimedListing,
    divisions: Sequence[ClaimedDivision],
    actor: permissions.Actor,
    db: AsyncSession,
) -> EventClaimToReviewOut:
    row = claim.row
    is_waiting = row.status == "pending"
    loses_badge = is_waiting and _would_lose_badge(listing, claim)
    return EventClaimToReviewOut.model_validate(
        {
            "id": row.id,
            "status": row.status,
            "account_email": claim.account.email,
            "host_profile": profile_summary(claim.host_profile) if claim.host_profile else None,
            "role": row.role,
            "contact_method": row.contact_method,
            "contact": row.contact,
            "description": row.description,
            "has_proof": row.proof_path is not None,
            "created_at": row.created_at,
            "reviewed_at": row.reviewed_at,
            "staff_note": row.review_note,
            "reason_for_host": row.reason_for_host,
            "cant_approve_reason": await _cant_approve_reason(claim, listing, actor, db)
            if is_waiting
            else None,
            "cant_reject_reason": await _cant_reject_reason(claim, listing, actor, db)
            if is_waiting
            else None,
            "cant_undo_reason": await _cant_undo_reason(claim, listing, actor, db)
            if row.status == "approved"
            else None,
            "loses_badge": loses_badge,
            "loses_header_image": loses_badge and listing.shows_own_header,
            "divisions": [_division_view(division, claim) for division in divisions],
        }
    )


async def _cant_approve_reason(
    claim: _Claim, listing: ClaimedListing, actor: permissions.Actor, db: AsyncSession
) -> str | None:
    try:
        await _require_approvable(claim, listing, actor, db, lock=False)
    except DomainError as refused:
        return refused.message
    return None


async def _cant_reject_reason(
    claim: _Claim, listing: ClaimedListing, actor: permissions.Actor, db: AsyncSession
) -> str | None:
    try:
        await _require_reviewable(claim, listing, actor, "reject_event_claim", db, lock=False)
    except DomainError as refused:
        return refused.message
    return None


async def _cant_undo_reason(
    claim: _Claim, listing: ClaimedListing, actor: permissions.Actor, db: AsyncSession
) -> str | None:
    try:
        await _require_undoable(claim, listing, actor, db, lock=False)
    except DomainError as refused:
        return refused.message
    return None


# ---- the proof picture --------------------------------------------------------------------


async def proof_link(
    staff_id: str, claim_id: uuid.UUID, db: AsyncSession, supabase: AsyncClient
) -> str:
    """A link that opens the claim's proof picture, for a few minutes."""

    await permissions.require_staff_action(staff_id, "see_event_claims", db)
    claim = await db.get(EventClaims, claim_id)
    if claim is None:
        raise NotFound(_CLAIM_GONE)
    if claim.proof_path is None:
        raise NotFound("This claim's proof picture was deleted.")
    try:
        return await sign_link(claim.proof_path, _PROOF_LINK_SECONDS, supabase)
    except Exception:
        logger.exception("Could not sign the proof link of claim %s", claim_id)
        raise HTTPException(502, "Could not open the proof picture. Try again.") from None


# ---- reviewing ----------------------------------------------------------------------------


async def approve_claim(
    staff: LoginClaims,
    claim_id: uuid.UUID,
    staff_note: str | None,
    picked: PickedDivisions,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> None:
    """
    Makes the claimant the owner and host of the listing, and of the League Divisions picked with it.
    Rejects the other claims waiting on those, and tells every host once. Refused with what GET gives
    as the claim's cantApproveReason, or if the divisions without an owner changed since staff saw
    them.

    ::param staff_note only staff see it
    """

    claim, listing = await _lock_to_review(claim_id, db, with_listings=picked.shown)
    actor = await permissions.actor_on_whole(staff["sub"], listing.target, db)
    host_profile = await _require_approvable(claim, listing, actor, db, lock=True)
    divisions = await require_unchanged(listing.event.id, picked, db)
    given = [listing.event, *divisions]
    await give_owner(
        given,
        ClaimedOwner(
            account_id=claim.account.id, host_profile_id=host_profile.id, claim_id=claim_id
        ),
        db,
    )
    claim.row.status = "approved"
    claim.row.reviewed_at = clock.now()
    claim.row.review_note = staff_note or None
    log_staff_action(
        db,
        staff,
        "event_claim_approve",
        {
            "claim_id": str(claim_id),
            "event_id": listing.target.public_id,
            "event_name": listing.name,
            "account_id": str(claim.account.id),
            "note": claim.row.review_note,
            **_picked_in_log(picked),
        },
    )
    await _approve_own_claims_on(
        divisions, claim.account.id, f"Approved with this host's claim on {listing.name}.", db
    )
    emails = [
        tell_approved(claim.row, listing, claim.account.email, db),
        *await reject_waiting_claims([event.id for event in given], _LOST_TO_ANOTHER, db),
    ]
    await db.commit()
    after_commit.listing_caches.clear()
    send_after_commit(emails, after_commit)


def _picked_in_log(picked: PickedDivisions) -> dict[str, str]:
    if not picked.shown:
        return {}
    return {
        "divisions": ", ".join(str(event_id) for event_id in picked.included),
        "divisions_left_out": ", ".join(str(event_id) for event_id in picked.left_out),
    }


async def _approve_own_claims_on(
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
                _is_waiting(),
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


async def give_moved_division(
    division: Events, owner: ClaimedOwner, parent_name: str, db: AsyncSession
) -> list[OutcomeEmail]:
    """
    Gives a division nobody owns to the owner of the League Parent uSync staff moved it into, and
    settles the claims waiting on it. The caller has the owner from
    claimed_divisions.owner_of_new_division, then locked the division, and commits.

    ::return the emails, for claim_outcomes.send_after_commit
    """

    await give_owner([division], owner, db)
    own_claims = await _approve_own_claims_on(
        [division],
        owner.account_id,
        f"Approved by moving it into {parent_name}, which this host owns.",
        db,
    )
    listing = (await claimed_listings([division.id], db))[division.id]
    email = (
        await db.execute(select(UsersParent.email).where(UsersParent.id == owner.account_id))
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


async def reject_claim(
    staff: LoginClaims,
    claim_id: uuid.UUID,
    reason_for_host: str,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> None:
    """
    Rejects one claim and tells its host why. Final for that claim, but they can file a new one. Refused
    with what GET gives as the claim's cantRejectReason.

    ::param reason_for_host the host reads it
    """

    claim, listing = await _lock_to_review(claim_id, db)
    actor = await permissions.actor_on_whole(staff["sub"], listing.target, db)
    await _require_reviewable(claim, listing, actor, "reject_event_claim", db, lock=True)
    log_staff_action(
        db,
        staff,
        "event_claim_reject",
        {
            "claim_id": str(claim_id),
            "event_id": listing.target.public_id,
            "event_name": listing.name,
            "account_id": str(claim.account.id),
            "reason": reason_for_host,
        },
    )
    email = _reject(claim.row, listing, claim.account.email, reason_for_host, db)
    await db.commit()
    send_after_commit([email], after_commit)


def _reject(
    claim: EventClaims, listing: ClaimedListing, email: str, reason_for_host: str, db: AsyncSession
) -> OutcomeEmail:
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
    waiting = and_(_is_waiting(), EventClaims.event_id.in_(event_ids))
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
        _reject(claim, listings[claim.event_id], email_of[claim.account_id], reason_for_host, db)
        for claim in claims
    ]


# ---- undoing an approval ------------------------------------------------------------------


async def claim_to_undo(staff_id: str, claim_id: uuid.UUID, db: AsyncSession) -> ClaimToUndoOut:
    """What undo_claim would take back, as it is now. Refused as undoing it would be."""

    claims = await _claims(EventClaims.id == claim_id, db)
    if not claims:
        raise NotFound(_CLAIM_GONE)
    [claim] = claims
    listing = (await claimed_listings([claim.row.event_id], db))[claim.row.event_id]
    actor = await permissions.actor_on_whole(staff_id, listing.target, db)
    await _require_undoable(claim, listing, actor, db, lock=False)
    divisions = await divisions_from(claim.row, db)
    # Divisions are leagues, which have no address.
    lan = await db.get(LanEvents, listing.event.id)
    return ClaimToUndoOut(
        listing=_listing_view(listing),
        images=images_out(listing.own_images),
        location=lan.location if lan else None,
        address=lan.typed_address if lan else None,
        divisions=[
            ListingToTakeBackOut(
                listing=_listing_view(division),
                images=images_out(division.own_images),
                location=None,
                address=None,
            )
            for division in divisions
        ],
    )


async def undo_claim(
    staff: LoginClaims,
    claim_id: uuid.UUID,
    reason_for_host: str,
    picked: PickedDivisions,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> None:
    """
    Takes the listing, and the divisions picked with it, back from the host whose claim was approved,
    and removes everyone invited to help run its bracket. Nothing else about it is rolled back. Refused
    with what GET gives as the claim's cantUndoReason, or if the divisions the host got from it changed
    since staff saw them.

    ::param reason_for_host the host reads it
    """

    claim, listing = await _lock_to_review(claim_id, db, with_listings=picked.shown)
    actor = await permissions.actor_on_whole(staff["sub"], listing.target, db)
    await _require_undoable(claim, listing, actor, db, lock=True)
    taken_back = [listing, *await picked_from(claim.row, picked, db)]
    event_ids = [each.event.id for each in taken_back]
    await remove_owner(event_ids, db)
    removed_admins = await _remove_event_admins(event_ids, db)
    await _revoke_claims_on(event_ids, claim.account.id, reason_for_host, db)
    log_staff_action(
        db,
        staff,
        "event_claim_undo",
        {
            "claim_id": str(claim_id),
            "event_id": listing.target.public_id,
            "event_name": listing.name,
            "account_id": str(claim.account.id),
            "reason": reason_for_host,
            "event_admins_removed": ", ".join(removed_admins),
            **_picked_in_log(picked),
        },
    )
    email = tell_undone(claim.row, listing, claim.account.email, reason_for_host, db)
    await db.commit()
    after_commit.listing_caches.clear()
    send_after_commit([email], after_commit)


async def _remove_event_admins(event_ids: Collection[uuid.UUID], db: AsyncSession) -> list[str]:
    """
    Removes the event admins and pending invites of the events' brackets, which the caller has locked.
    A listed LAN's bracket has no match chats they could still be in.

    ::return their usernames
    """

    removed = await db.scalars(
        delete(BracketEventAdmins)
        .where(
            BracketEventAdmins.event_id.in_(
                select(BracketEvents.id).where(BracketEvents.event_id.in_(event_ids))
            )
        )
        .returning(BracketEventAdmins.profile_id)
    )
    names = await db.scalars(
        select(Profiles.username).where(Profiles.id.in_(removed.all())).order_by(Profiles.username)
    )
    return list(names)


async def _revoke_claims_on(
    event_ids: Collection[uuid.UUID], account_id: uuid.UUID, reason_for_host: str, db: AsyncSession
) -> None:
    """
    The claim that's undone, and the host's own approved ones on divisions that go with it
    (_approve_own_claims_on).
    """

    claims = await db.scalars(
        select(EventClaims)
        .where(
            EventClaims.status == "approved",
            EventClaims.account_id == account_id,
            EventClaims.event_id.in_(event_ids),
        )
        .order_by(EventClaims.id)
        .with_for_update()
    )
    for claim in claims:
        # When it was reviewed stays, as that decides when its proof picture is deleted.
        claim.status = "revoked"
        claim.reason_for_host = reason_for_host


async def _require_undoable(
    claim: _Claim,
    listing: ClaimedListing,
    actor: permissions.Actor,
    db: AsyncSession,
    *,
    lock: bool,
) -> None:
    """
    The one rule for undoing an approval: who may, when, and only if this claim is where the listing's
    owner came from.

    ::param lock as _require_reviewable
    """

    reviewer = permissions.reviewing_claim_of(actor, claim.account.id)
    permissions.require(reviewer, "undo_event_claim")
    if claim.row.status == "revoked":
        raise Conflict("This claim's approval has already been undone.")
    if claim.row.status != "approved":
        raise Conflict("This claim wasn't approved, so there's nothing to undo.")
    await permissions.require_on_whole(reviewer, listing.target, "undo_event_claim", db, lock=lock)
    event = listing.event
    if event.approved_claim_id == claim.row.id:
        return
    if event.user_id is None:
        raise Conflict("Nobody owns this listing any more, so there's nothing to undo.")
    parents_claim = await _claim_it_came_with(event, claim.account.id, db)
    if parents_claim is not None:
        parent = (await claimed_listings([parents_claim.event_id], db))[parents_claim.event_id]
        raise Conflict(
            f"This host got it with their claim on {parent.name}, so it can only be taken back by "
            "undoing that one."
        )
    raise Conflict("This listing's owner didn't come from this claim, so it can't be undone.")


async def _claim_it_came_with(
    event: Events, account_id: uuid.UUID, db: AsyncSession
) -> EventClaims | None:
    """The account's claim on the event's League Parent, if that's what made them its owner."""

    if event.approved_claim_id is None:
        return None
    approved = await db.get_one(EventClaims, event.approved_claim_id)
    is_theirs = approved.account_id == account_id and approved.event_id != event.id
    return approved if is_theirs else None


# ---- what every review starts with ---------------------------------------------------------


async def _lock_to_review(
    claim_id: uuid.UUID, db: AsyncSession, *, with_listings: Collection[uuid.UUID] = ()
) -> tuple[_Claim, ClaimedListing]:
    """
    The claim and its listing as they are once the claimant's account, the listing and the claim are
    locked. Not Found if any of them is gone.

    ::param with_listings others to lock with it. Later would be out of lock_listings' order
    """

    found = (
        await db.execute(
            select(EventClaims.account_id, EventClaims.event_id).where(EventClaims.id == claim_id)
        )
    ).first()
    if found is None:
        raise NotFound(_CLAIM_GONE)
    account_id, event_id = found
    await hold_owner(event_id, db)
    # Before the listing, as deleting the account or its host profile does.
    await lock_account_if_any(account_id, db)
    await lock_listings([event_id, *with_listings], db)
    await db.execute(select(EventClaims.id).where(EventClaims.id == claim_id).with_for_update())
    claims = await _claims(EventClaims.id == claim_id, db)
    if not claims:
        raise NotFound(_CLAIM_GONE)
    return claims[0], (await claimed_listings([event_id], db))[event_id]


async def _require_reviewable(
    claim: _Claim,
    listing: ClaimedListing,
    actor: permissions.Actor,
    action: Literal["approve_event_claim", "reject_event_claim"],
    db: AsyncSession,
    *,
    lock: bool,
) -> None:
    """
    Refuses reviewing a claim that's been reviewed, or by staff who can't, or when the listing's stage
    doesn't allow it.

    ::param lock row-lock the listing's bracket, as the caller has the listing
    """

    reviewer = permissions.reviewing_claim_of(actor, claim.account.id)
    permissions.require(reviewer, action)
    if claim.row.status != "pending":
        raise Conflict("This claim has already been reviewed.")
    await permissions.require_on_whole(reviewer, listing.target, action, db, lock=lock)


async def _require_approvable(
    claim: _Claim,
    listing: ClaimedListing,
    actor: permissions.Actor,
    db: AsyncSession,
    *,
    lock: bool,
) -> Profiles:
    """
    The one rule for approving a claim: who may, and whether the listing and claimant still allow it.

    ::param lock as _require_reviewable
    ::return the claimant's host profile
    """

    await _require_reviewable(claim, listing, actor, "approve_event_claim", db, lock=lock)
    if listing.event.user_id is not None:
        raise Conflict("This listing already has an owner on uSync.")
    if claim.host_profile is None:
        raise Conflict(
            "The claimant has deleted their host profile. You can approve this once they make a new "
            "one."
        )
    return claim.host_profile
