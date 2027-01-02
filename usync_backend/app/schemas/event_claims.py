import re
import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.services.claimed_listings import ClaimedKind

ClaimRole = Literal["owner", "organizer", "staff", "other"]
ContactMethod = Literal["email", "discord", "twitter"]
ClaimStatus = Literal["pending", "approved", "rejected", "revoked"]

MIN_DESCRIPTION = 30
MAX_DESCRIPTION = 2000

# Same rules as the frontend form; these are the ones that count.
CONTACT_PATTERNS = {
    "email": re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$"),
    "discord": re.compile(r"^\S{2,32}$"),
    "twitter": re.compile(r"^@?\w{1,15}$"),
}


class EventClaimIn(BaseModel):
    """
    The form fields of POST /host/event-claims (the proof image is a separate file field).
    The event is named only by its id: the backend looks up its name and type itself.
    """

    event_id: uuid.UUID
    role: ClaimRole
    description: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=MIN_DESCRIPTION, max_length=MAX_DESCRIPTION
        ),
    ]
    contact_method: ContactMethod
    contact: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]

    @model_validator(mode="after")
    def check_contact(self) -> Self:
        if not CONTACT_PATTERNS[self.contact_method].match(self.contact):
            raise ValueError(f"That doesn't look like a valid {self.contact_method} contact.")

        return self


class ClaimRefusalOut(BaseModel):
    status: Literal["rejected", "revoked"] = Field(
        description="Revoked: it was approved, and uSync staff undid that"
    )
    reason: str | None = Field(
        description="What uSync staff told the host. Null for one reviewed before they had to say"
    )


class ClaimTargetOut(BaseModel):
    """
    GET /host/event-claims/events/{event_id}: what the claim page needs to show before the form.
    `owned` means another account already owns it; `pending_claim` means this account already has a
    claim under review. `cancelled` means the event was called off. Any of them means the form
    shouldn't be shown.
    """

    event_id: uuid.UUID
    name: str
    event_type: str = Field(
        description='`kind`, but "lan" for a convention and "league" for a League Parent, as it was'
        " before there was a `kind`"
    )
    kind: ClaimedKind
    owned: bool
    pending_claim: bool
    cancelled: bool
    last_refusal: ClaimRefusalOut | None = Field(
        description="Why this account's last claim on it was turned down. Null if that one is waiting"
        " or approved, or there is none"
    )


class EventClaimOut(BaseModel):
    """
    The created claim. Contact details and the proof path are never echoed back.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_id: uuid.UUID
    status: ClaimStatus
    created_at: datetime
