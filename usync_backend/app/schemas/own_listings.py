import uuid
from datetime import date, datetime

from pydantic import Field

from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import DraftEventType
from app.services.stage_names import ListedStage


class OwnListingOut(CamelModel):
    id: uuid.UUID
    name: str
    event_type: DraftEventType
    game: str | None = Field(description="Its name. Null for a convention")
    starts_at: datetime | None = Field(
        description="Null, with the last day and timezone, for a league without dates or between"
        " seasons"
    )
    end_date: date | None = Field(description="The last day, in its timezone")
    timezone: str | None = Field(
        description="A LAN's or convention's is the venue's. Eastern if the event doesn't say"
    )
    stage: ListedStage
    path: str = Field(
        description="With its leading slash. A league's is under its game's leagues. A listed"
        " tournament has one before it has a page"
    )


class OwnListingsOut(CamelModel):
    events: list[OwnListingOut]
    next_cursor: str | None = Field(description="Null on the last page")
