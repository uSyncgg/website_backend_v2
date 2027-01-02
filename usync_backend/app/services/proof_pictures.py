import uuid
from collections.abc import Collection
from datetime import timedelta
from typing import NewType

from sqlalchemy import ColumnElement, NotNullable, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core import clock
from app.core.supabase import connect_supabase
from app.models.event_claims import EventClaims
from app.services.images import remove_folder, remove_images

# The picture a host proves an Event Claim with. It can show personal details, so the bucket is
# private: only a link the backend signs opens one, and only for a while. It's deleted once it's no
# longer needed: 90 days after the claim's review, or with the claim's event or account.

# A picture's path in the bucket, <account_id>/<claim_id>.webp.
ProofPicture = NewType("ProofPicture", str)

PROOF_BUCKET = "event_proof_images"
_RETENTION = timedelta(days=90)
# A sweep's most, as Supabase limits how many files one call deletes. The next sweep does the rest.
_DELETED_AT_ONCE = 500


async def store(
    image: bytes, account_id: str, claim_id: uuid.UUID, supabase: AsyncClient
) -> ProofPicture:
    """
    Uploads the picture of a claim that's about to be filed. Raises StorageException if it can't be.

    ::param image from read_image_upload
    """

    path = ProofPicture(f"{account_id}/{claim_id}.webp")
    await supabase.storage.from_(PROOF_BUCKET).upload(
        path, image, {"content-type": "image/webp", "upsert": "false"}
    )
    return path


async def sign_link(path: str, seconds: int, supabase: AsyncClient) -> str:
    """A link that opens a picture for anyone who has it, until it expires."""

    signed = await supabase.storage.from_(PROOF_BUCKET).create_signed_url(path, seconds)
    url = signed["signedURL"]
    if url is None:
        raise ValueError(f"Supabase signed no link for {path}")
    return url


async def of_events(event_ids: Collection[uuid.UUID], db: AsyncSession) -> list[ProofPicture]:
    """
    The pictures of every claim on these listings, for delete_pictures. Ask before deleting the
    listings, as their claims go with them.
    """

    return await _pictures(EventClaims.event_id.in_(event_ids), db)


async def of_account(account_id: uuid.UUID, db: AsyncSession) -> list[ProofPicture]:
    """of_events, for the account's own claims."""

    return await _pictures(EventClaims.account_id == account_id, db)


async def _pictures(claims: ColumnElement[bool], db: AsyncSession) -> list[ProofPicture]:
    paths = await db.scalars(
        select(NotNullable(EventClaims.proof_path)).where(
            claims, EventClaims.proof_path.is_not(None)
        )
    )
    return [ProofPicture(path) for path in paths]


async def delete_pictures(pictures: Collection[ProofPicture], supabase: AsyncClient) -> bool:
    """
    When their claims go too, call it once that's committed. A failure is logged, not raised.

    ::return whether they're deleted
    """

    return await remove_images(PROOF_BUCKET, list(pictures), supabase)


async def delete_all_of(account_id: str, supabase: AsyncClient) -> None:
    """Whatever a deleted account still has stored. A failure is logged, not raised."""

    await remove_folder(PROOF_BUCKET, account_id, supabase)


async def delete_due(db: AsyncSession) -> int:
    """
    Deletes the pictures of claims reviewed 90 days ago (the background sweeper). It commits, as no
    transaction should be open while storage answers. The claims say they have no picture only once
    it's really gone, so one that storage couldn't delete is tried again by the next sweep.

    ::return how many were deleted
    """

    due = list(
        await db.scalars(
            select(NotNullable(EventClaims.proof_path))
            .where(
                ~EventClaims.is_waiting,
                EventClaims.proof_path.is_not(None),
                EventClaims.reviewed_at < clock.now() - _RETENTION,
            )
            .order_by(EventClaims.reviewed_at)
            .limit(_DELETED_AT_ONCE)
        )
    )
    await db.commit()
    if not due:
        return 0
    if not await delete_pictures([ProofPicture(path) for path in due], await connect_supabase()):
        return 0
    await db.execute(
        update(EventClaims).where(EventClaims.proof_path.in_(due)).values(proof_path=None)
    )
    await db.commit()
    return len(due)
