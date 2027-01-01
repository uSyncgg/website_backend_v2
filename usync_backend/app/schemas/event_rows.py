import uuid
from datetime import date, datetime

from pydantic import Field

from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import DraftEventType


class EventRowOut(CamelModel):
    """An event in a list of a host's events (current_first)."""

    id: uuid.UUID
    name: str
    event_type: DraftEventType
    game: str | None = Field(description="Its name. Null for a convention")
    starts_at: datetime | None = Field(
        description="Null, with the last day and timezone, if it has no dates to show, such as a"
        " league between seasons"
    )
    end_date: date | None = Field(description="The last day, in its timezone")
    timezone: str | None = Field(
        description="A LAN's or convention's is the venue's. Eastern if the event doesn't say"
    )
    path: str = Field(description="With its leading slash. A league's is under its game's leagues")
