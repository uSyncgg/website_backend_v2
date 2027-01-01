import uuid
from datetime import datetime
from typing import Annotated

from pydantic import Field, StringConstraints

from app.schemas.brackets import CamelModel
from app.schemas.event_claims import ClaimRole, ClaimStatus, ContactMethod
from app.schemas.users import ProfileSummary
from app.services.claimed_listings import ClaimedKind


class ClaimedListingOut(CamelModel):
    """What a claim is for: a listed event, a listed platform or a League Parent."""

    event_id: uuid.UUID
    name: str
    kind: ClaimedKind
    path: str | None = Field(
        description="Its page's path on the site. Null for an event uSync hosts by now"
    )
    verified: bool


class ClaimedDivisionOut(CamelModel):
    """A League Division of the League Parent a claim is for."""

    listing: ClaimedListingOut
    has_owner: bool = Field(description="It stays its owner's, so it isn't one to pick")
    claimed_by_others: bool = Field(
        description="Whether another host has a claim waiting on the division itself. Giving it away"
        " rejects that claim"
    )
    loses_badge: bool = Field(description="The claim's `losesBadge`, for this division")
    loses_header_image: bool = Field(
        description="The claim's `losesHeaderImage`, for this division"
    )


class EventClaimToReviewOut(CamelModel):
    id: uuid.UUID
    status: ClaimStatus
    account_email: str
    host_profile: ProfileSummary | None = Field(
        description="Null if the claimant has deleted it since"
    )
    role: ClaimRole = Field(description="What they say they are. It gives them nothing")
    contact_method: ContactMethod
    contact: str
    description: str
    has_proof: bool = Field(description="False once its picture is deleted")
    created_at: datetime
    reviewed_at: datetime | None = Field(
        description="Null while it's waiting, and for one reviewed before the site did that"
    )
    staff_note: str | None = Field(description="Only uSync staff ever see it")
    reason_for_host: str | None = Field(description="Why it was rejected, or its approval undone")
    cant_approve_reason: str | None = Field(
        description="Why the staff member asking can't approve it now. Null if they can, and once"
        " it's reviewed"
    )
    cant_reject_reason: str | None = Field(description="As cantApproveReason, for rejecting it")
    loses_badge: bool = Field(
        description="Whether approving it takes the listing's Verified badge away"
    )
    loses_header_image: bool = Field(
        description="Whether approving it hides the listing's own Header Image, as only a verified"
        " event shows one"
    )
    divisions: list[ClaimedDivisionOut] = Field(
        description="A waiting claim's League Parent's divisions that aren't cancelled, by name."
        " Empty for any other claim"
    )


class ClaimsOnListingOut(CamelModel):
    listing: ClaimedListingOut
    claims: list[EventClaimToReviewOut] = Field(
        description="Every waiting claim on it, the oldest first, or one reviewed claim"
    )


class ClaimsToReviewOut(CamelModel):
    listings: list[ClaimsOnListingOut]
    next_cursor: str | None = Field(description="Null on the last page")


class PickedDivisionsIn(CamelModel):
    """Together, every division that was shown without an owner."""

    included: list[uuid.UUID] = Field(max_length=500, description="Given to the claimant too")
    left_out: list[uuid.UUID] = Field(max_length=500, description="Still nobody's")


class ClaimApprovalIn(CamelModel):
    staff_note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = (
        Field(default=None, description="Only uSync staff ever see it")
    )
    divisions: PickedDivisionsIn | None = Field(
        default=None, description="Needed for a League Parent that has divisions without an owner"
    )


class ClaimRejectionIn(CamelModel):
    reason_for_host: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ] = Field(description="The host is sent it, and sees it on the claim page")


class ProofLinkOut(CamelModel):
    url: str
