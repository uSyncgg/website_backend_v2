from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.brackets import BracketEntrySource
from app.models.pass_orders import PassAnswers, PassPlayer
from app.schemas.lan_entrants import PossibleDuplicate
from app.services import PassOrderStatus

# Staff Pass View: listed LANs that sell passes through uSync's checkout. Read-only, apart from
# the bracket of the LAN's main event.


class StaffPassEventHeader(BaseModel):
    id: UUID
    name: str
    date: str = Field(description='The dates at the venue, as text, e.g. "December 12 - 13, 2026".')
    path: str = Field(
        description='With its leading slash, e.g. "/basai-crown-series". '
        "The public pass page is /passes{path}."
    )


class StaffPassEventSummary(StaffPassEventHeader):
    """One row of the Passes tab."""

    tier_count: int
    total_paid: int = Field(
        description="Paid pass orders on every pass tier, inactive ones included."
    )
    total_capacity: int | None = Field(
        description="Each shared pass capacity once, plus each active pass tier outside one. "
        "Null if any of those tiers is unlimited."
    )
    sold_out: bool = Field(
        description="Every active pass tier has nothing remaining, counting its shared pass capacity."
    )


class StaffPassCounts(BaseModel):
    # Counted from pass orders, never from the stored sold counters: those include expired holds
    # the sweeper hasn't released yet.
    paid: int
    held: int = Field(description="Unpaid pass orders still inside their 30-minute pass hold.")


class StaffPassTier(StaffPassCounts):
    id: UUID
    name: str
    price_cents: int
    team_size: int
    is_active: bool
    capacity: int | None = Field(description="Null means unlimited.")
    remaining: int | None = Field(
        description="The lower of capacity - paid - held and its shared pass capacity's remaining. "
        "Null means unlimited."
    )
    limited_by_shared_capacity: bool = Field(
        description="True when the shared pass capacity, not the tier's own capacity, sets remaining."
    )
    shared_pass_capacity_id: UUID | None
    custom_field_labels: dict[str, str] = Field(
        description="Custom question labels by key. Only questions the host labelled; "
        "show the key for the rest."
    )
    player_field_labels: dict[str, str] = Field(
        description="Player field labels (socials) by key. Only fields the host labelled; "
        "show the key for the rest."
    )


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
    team_name: str | None = Field(
        description="Null when the pass tier doesn't need a team; show contact_username instead."
    )
    contact_username: str | None
    contact_email: str
    org_twitter: str | None
    players: list[PassPlayer] = Field(
        description='As the buyer sent them: each player\'s "gamertag" and "socials".'
    )
    custom_field_answers: PassAnswers
    paid_at: datetime | None = Field(
        description="Null until paid. Refunded pass orders keep theirs. An expired or canceled one "
        "has one if its payment landed after its slot was released."
    )
    price_cents: int
    platform_fee_cents: int
    total_cents: int
    status: PassOrderStatus
    stripe_payment_intent_id: str | None


class StaffPassBracket(BaseModel):
    """The bracket of a listed LAN's main event, on the LAN's own event."""

    public_id: str = Field(
        description="The hosted event's public id: seeded at /host/events/{public_id}/seeding, "
        "public at /brackets/{public_id}."
    )
    status: Literal["draft", "published", "complete"] = Field(
        description='"draft" until published, including before any seeding is saved.'
    )


class StaffPassBracketFormat(BaseModel):
    key: str
    label: str
    description: str
    hasFinal: bool = Field(description="Whether a different finals best of applies.")
    minEntrants: int


class StaffPassBracketFormatsOut(BaseModel):
    """Every format a listed LAN bracket can use, including the listed-only ones."""

    formats: list[StaffPassBracketFormat]


class StaffPassEventOut(BaseModel):
    """One listed LAN's pass page."""

    generated_at: datetime
    event: StaffPassEventHeader
    pass_tiers: list[StaffPassTier]
    shared_pass_capacities: list[StaffSharedPassCapacity]
    pass_orders: list[StaffPassOrder] = Field(
        description="Newest paid first; pass orders never paid come after, newest placed first."
    )
    bracket: StaffPassBracket | None = Field(
        description="The main event's bracket. Null until it's created."
    )


class StaffPassEntrant(BaseModel):
    """One entrant of a listed LAN's bracket: from a paid competitor pass order, or hand-added."""

    id: UUID = Field(description="The bracket entry's id, as in the hosted event's seeds.")
    source: BracketEntrySource
    pass_order_id: UUID | None = Field(
        description="The paid pass order it came from. Null for hand-added entrants."
    )
    name: str = Field(description="The entrant's current team name.")
    purchased_name: str | None = Field(
        description="The team name on its pass order, as bought. Null for hand-added entrants."
    )
    gamertags: list[str]
    excluded: bool = Field(description="Kept out of the bracket by staff, without a refund.")


class StaffPassEntrantsOut(BaseModel):
    """The entrant list of a listed LAN's bracket. Reconciled from paid orders while a draft."""

    bracket: StaffPassBracket
    team_size: int = Field(description="Players per team, from the competitor pass tiers.")
    entrants: list[StaffPassEntrant] = Field(
        description="In registration order: pass order entrants by payment time, hand-added "
        "ones by when they were added."
    )
    possible_duplicates: list[PossibleDuplicate] = Field(
        description="Pass order entrants (not excluded) whose purchased name another entrant in "
        "the bracket already has, ignoring case: staff remove one or exclude the order."
    )
