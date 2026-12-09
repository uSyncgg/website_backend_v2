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


class AdminPassEventsOut(BaseModel):
    generated_at: datetime
    events: list[AdminPassEventSummary]


class AdminPassEventOut(BaseModel):
    """One listed LAN's pass page."""

    generated_at: datetime
    event: AdminPassEventHeader
