import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core.dependencies import (
    AfterCommit,
    LoginClaims,
    get_after_commit,
    get_db,
    get_readonly_db,
    get_supabase,
    require_admin,
)
from app.core.limiter import MODERATE, limiter
from app.schemas.claim_review import (
    ClaimApprovalIn,
    ClaimRejectionIn,
    ClaimsToReviewOut,
    ClaimToUndoOut,
    ClaimUndoIn,
    PickedDivisionsIn,
    ProofLinkOut,
)
from app.services import claim_review
from app.services.claim_review import ClaimList
from app.services.claimed_divisions import PickedDivisions

# uSync staff only. Hosts file claims through event_claims.py.
router = APIRouter(prefix="/admin/event-claims", tags=["Admin"])


@router.get("", response_model=ClaimsToReviewOut)
@limiter.limit(MODERATE)
async def claimsToReview(
    request: Request,
    response: Response,
    which: Annotated[ClaimList, Query(alias="list")] = "waiting",
    listing: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> ClaimsToReviewOut:
    """
    The Event Claims waiting for a review, a page of listings at a time, the one waiting longest first,
    each with every claim waiting on it. With `list=reviewed`, the reviewed ones, latest first, one claim
    to a listing. `listing`, an event id, leaves only the claims on that one.
    """

    return await claim_review.claims_to_review(
        claims["sub"], which, db, on_listing=listing, cursor=cursor, limit=limit
    )


@router.get("/{claim_id}/proof", response_model=ProofLinkOut)
@limiter.limit(MODERATE)
async def claimProof(
    request: Request,
    response: Response,
    claim_id: uuid.UUID,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
    supabase: AsyncClient = Depends(get_supabase),
) -> ProofLinkOut:
    """A link to the claim's proof picture, which works for 10 minutes. 404 once it's deleted."""

    return ProofLinkOut(url=await claim_review.proof_link(claims["sub"], claim_id, db, supabase))


@router.post("/{claim_id}/approve", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(MODERATE)
async def approveClaim(
    request: Request,
    response: Response,
    claim_id: uuid.UUID,
    body: ClaimApprovalIn,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> None:
    """
    Makes the claimant the listing's owner, with their host profile as its host, and rejects the other
    claims waiting on it. Every host is told in the app and by email. 409 with the claim's
    `cantApproveReason` if it can't be approved, 403 if this staff member can't. Audit logged.

    A League Parent's claim also gives the divisions in `divisions.included`. 409 unless `divisions` has
    exactly those that have no owner now, as the claim's own `divisions` gave them.
    """

    await claim_review.approve_claim(
        claims, claim_id, body.staff_note, _picked(body.divisions), db, after_commit
    )


def _picked(sent: PickedDivisionsIn | None) -> PickedDivisions:
    return PickedDivisions(sent.included, sent.left_out) if sent else PickedDivisions()


@router.post("/{claim_id}/reject", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(MODERATE)
async def rejectClaim(
    request: Request,
    response: Response,
    claim_id: uuid.UUID,
    body: ClaimRejectionIn,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> None:
    """
    Rejects one waiting claim, and tells its host why in the app and by email. They can file a new one.
    409 if it's been reviewed already, 403 if this staff member can't. Audit logged.
    """

    await claim_review.reject_claim(claims, claim_id, body.reason_for_host, db, after_commit)


@router.get("/{claim_id}/undo", response_model=ClaimToUndoOut)
@limiter.limit(MODERATE)
async def claimToUndo(
    request: Request,
    response: Response,
    claim_id: uuid.UUID,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> ClaimToUndoOut:
    """
    What undoing an approved claim would take back, with the images and address each listing has now.
    Refused as undoing it would be.
    """

    return await claim_review.claim_to_undo(claims["sub"], claim_id, db)


@router.post("/{claim_id}/undo", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(MODERATE)
async def undoClaim(
    request: Request,
    response: Response,
    claim_id: uuid.UUID,
    body: ClaimUndoIn,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> None:
    """
    Undoes an approval: the listing has no owner or host again, its bracket's event admins and pending
    invites are removed, and the host is told why in the app and by email. Its bracket, images, address
    and text stay as they are. 409 with the claim's `cantUndoReason` if it can't be undone, 403 if this
    staff member can't. Audit logged.

    The divisions in `divisions.included` are taken back too. 409 unless `divisions` has exactly those
    GET gives now.
    """

    await claim_review.undo_claim(
        claims, claim_id, body.reason_for_host, _picked(body.divisions), db, after_commit
    )
