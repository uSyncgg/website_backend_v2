from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.event_registration import PassAnswers, PassPlayer
from app.services import PassOrderStatus

# Staff Pass View: listed LANs that sell passes through uSync's checkout. Read-only.


class StaffPassEventHeader(BaseModel):
    id: UUID
    name: str
    # Free text as the listing stores it; listed LANs have no real date column.
    date: str
    # With its leading slash, e.g. "/basai-crown-series". The public pass page is /passes{path}.
    path: str


class StaffPassEventSummary(StaffPassEventHeader):
    """One row of the Passes tab."""

    tier_count: int
    # Paid pass orders on every pass tier, inactive ones included.
    total_paid: int
    # Each shared pass capacity once, plus each active pass tier outside one. None if any of those
    # tiers is unlimited.
    total_capacity: int | None
    # Every active pass tier has nothing remaining, counting its shared pass capacity.
    sold_out: bool


class StaffPassCounts(BaseModel):
    # Counted from pass orders, never from the stored sold counters (those include expired holds).
    paid: int
    # Unpaid pass orders still inside their 30-minute pass hold.
    held: int


class StaffPassTier(StaffPassCounts):
    id: UUID
    name: str
    price_cents: int
    team_size: int
    is_active: bool
    # None means unlimited.
    capacity: int | None
    # The lower of capacity - paid - held and its shared pass capacity's remaining. None means
    # unlimited.
    remaining: int | None
    # True when the shared pass capacity, not the tier's own capacity, sets remaining.
    limited_by_shared_capacity: bool
    shared_pass_capacity_id: UUID | None
    # Only fields the host gave a label; show the key for the rest.
    custom_field_labels: dict[str, str]
    player_field_labels: dict[str, str]


class StaffSharedPassCapacity(StaffPassCounts):
    id: UUID
    name: str
    capacity: int
    remaining: int


class StaffPassEventsOut(BaseModel):
    generated_at: datetime
    events: list[StaffPassEventSummary]


class StaffPassOrder(BaseModel):
    """One pass order, with everything the buyer entered and paid."""

    id: UUID
    pass_tier_id: UUID
    pass_tier: str
    # None when the pass tier doesn't need a team; show contact_username instead.
    team_name: str | None
    contact_username: str | None
    contact_email: str
    org_twitter: str | None
    # As the buyer sent them: each player's "gamertag" and "socials".
    players: list[PassPlayer]
    custom_field_answers: PassAnswers
    # None until paid. Refunded pass orders keep theirs.
    paid_at: datetime | None
    price_cents: int
    platform_fee_cents: int
    total_cents: int
    status: PassOrderStatus
    stripe_payment_intent_id: str | None


class StaffPassEventOut(BaseModel):
    """One listed LAN's pass page."""

    generated_at: datetime
    event: StaffPassEventHeader
    pass_tiers: list[StaffPassTier]
    shared_pass_capacities: list[StaffSharedPassCapacity]
    # Newest paid first.
    pass_orders: list[StaffPassOrder]
