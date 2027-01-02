import logging
import uuid

from fastapi import BackgroundTasks, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from storage3.utils import StorageException
from supabase import AsyncClient

from app.core.errors import Conflict
from app.models.event_claims import EventClaims
from app.models.users import Profiles
from app.schemas.event_claims import ClaimRefusalOut, ClaimTargetOut, EventClaimIn
from app.services import event_lifecycle as lifecycle
from app.services import proof_pictures
from app.services.account_lock import lock_account_if_any
from app.services.claimed_listings import (
    ClaimedKind,
    ClaimedListing,
    claimed_listings,
    require_no_owner,
)
from app.services.email import send_event_claim_notification
from app.services.event_identity import lock_listings
from app.services.images import read_image_upload

logger = logging.getLogger(__name__)

PROOF_MAX_SIDE = 2048

# What the live claim page calls them, where that isn't their kind.
_EVENT_TYPES: dict[ClaimedKind, str] = {"convention": "lan", "league_parent": "league"}


async def _find_listing(event_id: uuid.UUID, db: AsyncSession) -> ClaimedListing:
    """Any listing, even one that can't be claimed any more. 404 for a hosted event or an unknown id."""

    listing = (await claimed_listings([event_id], db)).get(event_id)
    if listing is None or listing.event.hosting == "hosted":
        raise HTTPException(status_code=404, detail="This event could not be found.")
    return listing


def _require_claimable(listing: ClaimedListing) -> None:
    if lifecycle.is_cancelled(listing.event):
        raise Conflict(lifecycle.CANCELLED_CANT_CLAIM)
    require_no_owner(listing)


async def _last_refusal(
    event_id: uuid.UUID, account_id: str, db: AsyncSession
) -> ClaimRefusalOut | None:
    """Why the account's last claim on the listing was turned down, if it was."""

    last = await db.scalar(
        select(EventClaims)
        .where(EventClaims.event_id == event_id, EventClaims.account_id == account_id)
        .order_by(EventClaims.created_at.desc(), EventClaims.id.desc())
        .limit(1)
    )
    if last is None or last.status not in ("rejected", "revoked"):
        return None
    return ClaimRefusalOut.model_validate({"status": last.status, "reason": last.reason_for_host})


async def _has_pending_claim(event_id: uuid.UUID, account_id: str, db: AsyncSession) -> bool:
    stmt = select(EventClaims.id).where(
        EventClaims.event_id == event_id,
        EventClaims.account_id == account_id,
        EventClaims.is_waiting,
    )

    return (await db.execute(stmt)).first() is not None


async def _require_host(account_id: str, db: AsyncSession) -> None:
    """
    403 unless the account has a host profile. Checked here, not trusted from the frontend.
    """

    stmt = select(Profiles.id).where(Profiles.account_id == account_id, Profiles.type == "host")

    if (await db.execute(stmt)).first() is None:
        raise HTTPException(
            status_code=403,
            detail="Only host accounts can claim events. Make a host profile first.",
        )


async def get_claim_target(
    event_id: uuid.UUID, account_id: str, db: AsyncSession
) -> ClaimTargetOut:
    """
    What the claim page shows before the form: the event's real name and type, and whether
    it can still be claimed by this account.
    """

    listing = await _find_listing(event_id, db)

    return ClaimTargetOut(
        event_id=event_id,
        name=listing.name,
        event_type=_EVENT_TYPES.get(listing.kind, listing.kind),
        kind=listing.kind,
        owned=listing.event.user_id is not None,
        pending_claim=await _has_pending_claim(event_id, account_id, db),
        cancelled=lifecycle.is_cancelled(listing.event),
        last_refusal=await _last_refusal(event_id, account_id, db),
    )


async def submit_event_claim(
    claim: EventClaimIn,
    proof: UploadFile,
    account_id: str,
    account_email: str | None,
    db: AsyncSession,
    supabase: AsyncClient,
    background_tasks: BackgroundTasks,
) -> EventClaims:
    """
    Files a pending claim. Order matters: every cheap check runs before the image is processed
    and uploaded, and the upload is removed again if the row can't be saved.

    403 not a host · 404 unknown event · 409 cancelled / already owned / already pending · 413/422 bad image
    """

    await _require_host(account_id, db)

    listing = await _find_listing(claim.event_id, db)

    _require_claimable(listing)

    if await _has_pending_claim(claim.event_id, account_id, db):
        raise HTTPException(
            status_code=409, detail="You already have a claim for this event under review."
        )

    image = await read_image_upload(proof, max_side=PROOF_MAX_SIDE)

    claim_id = uuid.uuid4()

    try:
        picture = await proof_pictures.store(image, account_id, claim_id, supabase)
    except StorageException:
        logger.exception("Claim proof upload failed.")
        raise HTTPException(502, "Could not save your proof picture. Try again.")

    row = EventClaims(
        id=claim_id,
        event_id=claim.event_id,
        account_id=account_id,
        role=claim.role,
        description=claim.description,
        contact_method=claim.contact_method,
        contact=claim.contact,
        proof_path=picture,
    )

    try:
        # Again, as the account or its host profile can go during the upload, and the listing can get an
        # owner. Deleting the account locks it before it looks for its pictures, and an approval locks
        # the listing before it rejects the claims waiting on it, so neither can miss this one.
        await lock_account_if_any(uuid.UUID(account_id), db)
        await _require_host(account_id, db)
        await lock_listings([claim.event_id], db)
        _require_claimable(await _find_listing(claim.event_id, db))
        db.add(row)
        await db.commit()
    except IntegrityError:
        # Two submits racing past the pending check: the partial unique index stops the second.
        await db.rollback()
        await proof_pictures.delete_pictures([picture], supabase)
        raise HTTPException(
            status_code=409, detail="You already have a claim for this event under review."
        )
    except Exception:
        await db.rollback()
        await proof_pictures.delete_pictures([picture], supabase)
        raise

    await db.refresh(row)

    # After the response is sent, so the host never waits on (or fails because of) email.
    background_tasks.add_task(_notify_team, claim_id, listing.name, listing.kind, account_email)

    return row


async def _notify_team(
    claim_id: uuid.UUID, listing_name: str, listing_kind: ClaimedKind, claimant_email: str | None
) -> None:
    """Best effort: the claim is already saved, so a failure here is only logged."""

    try:
        await send_event_claim_notification(
            listing_name, listing_kind.replace("_", " "), claimant_email
        )
    except Exception:
        logger.exception("Could not send claim notification for claim %s", claim_id)
