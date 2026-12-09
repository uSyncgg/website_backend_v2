from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

# Staff Pass View: listed LANs that sell passes through uSync's checkout. Read-only.


class AdminPassEventHeader(BaseModel):
    id: UUID
    name: str
    # Free text as the listing stores it; listed LANs have no real date column.
    date: str
    # With its leading slash, e.g. "/basai-crown-series". The public pass page is /passes{path}.
    path: str


class AdminPassEventSummary(AdminPassEventHeader):
    """One row of the Passes tab."""

    tier_count: int
    # Paid pass orders on every pass tier, inactive ones included.
    total_paid: int
    # Each shared pass capacity once, plus each active pass tier outside one. None if any of those
    # tiers is unlimited.
    total_capacity: int | None
    # Every active pass tier has nothing remaining, counting its shared pass capacity.
    sold_out: bool


class AdminPassCounts(BaseModel):
    # Counted from pass orders, never from the stored sold counters (those include expired holds).
    paid: int
    # Unpaid pass orders still inside their 30-minute pass hold.
    held: int


class AdminPassTier(AdminPassCounts):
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


class AdminSharedPassCapacity(AdminPassCounts):
    id: UUID
    name: str
    capacity: int
    remaining: int


class AdminPassEventsOut(BaseModel):
    generated_at: datetime
    events: list[AdminPassEventSummary]


class AdminPassEventOut(BaseModel):
    """One listed LAN's pass page."""

    generated_at: datetime
    event: AdminPassEventHeader
    pass_tiers: list[AdminPassTier]
    shared_pass_capacities: list[AdminSharedPassCapacity]
