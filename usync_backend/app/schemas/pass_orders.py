import uuid
from typing import Any

from pydantic import BaseModel


class EventPassesOut(BaseModel):
    """
    Validation class for EventPasses being sent to the frontend.
    """

    id: uuid.UUID
    tier_name: str
    price_cents: int
    is_active: bool
    capacity: int | None
    sold_count: int
    pool_id: uuid.UUID | None = None
    pool_capacity: int | None = None
    pool_sold_count: int | None = None
    requires_team: bool
    form_fields: list[dict[str, Any]]
    player_fields: list[dict[str, Any]]
    team_size: int


class EventSubmissionIn(BaseModel):
    """
    Validation class for the EventSubmission payload from the frontend.
    """

    pass_tier_id: uuid.UUID
    team_name: str | None
    contact_username: str | None
    contact_email: str
    player_info: list[dict[str, Any]]
    custom_fields: dict[str, Any]
    org_twitter: str | None


class EventSubmissionOut(BaseModel):
    """
    Validation class for the pass order a submitted pass form made, sent to the frontend.
    """

    pass_order_id: uuid.UUID
    status: str = "pending"
    total_snapshot_cents: int


class EventSubmissionLegacyOut(BaseModel):
    """
    EventSubmissionOut as the old /event-registration API sends it. Remove with that API.
    """

    registration_id: uuid.UUID
    status: str = "pending"
    total_snapshot_cents: int


class PaymentIntentOut(BaseModel):
    """
    Validation class for the PaymentIntent information being sent to the frontend.
    """

    client_secret: str
    total_snapshot_cents: int


class ReceiptOut(BaseModel):
    """
    Validation class for the Receipt being sent to the frontend.
    """

    payment_status: str
    price_snapshot_cents: int
    fee_snapshot_cents: int
    total_snapshot_cents: int
    team_name: str | None
    contact_username: str | None
    contact_email: str
    player_info: list[dict[str, Any]]
    custom_fields: dict[str, Any]
    org_twitter: str | None
    event_path: str | None
