from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.models.event_registration import PassAnswers, PassPlayer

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


class AdminPassEventsOut(BaseModel):
    generated_at: datetime
    events: list[AdminPassEventSummary]


class AdminPassOrder(BaseModel):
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
    status: str
    stripe_payment_intent_id: str | None


class AdminPassEventOut(BaseModel):
    """One listed LAN's pass page."""

    generated_at: datetime
    event: AdminPassEventHeader
    # Newest paid first.
    pass_orders: list[AdminPassOrder]
