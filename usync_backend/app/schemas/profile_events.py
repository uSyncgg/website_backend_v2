import uuid
from datetime import date, datetime

from pydantic import Field

from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import DraftEventType
from app.services.stage_names import ListedStage, Stage


class ProfileEventOut(CamelModel):
    id: uuid.UUID
    bracket_public_id: str | None = Field(
        description="A hosted event's id, for its Bracket Page. Null for a listed event, even a LAN"
        " with a bracket"
    )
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
    # Every event has one, but League Parents and platforms, which come later, don't.
    stage: Stage | ListedStage | None = Field(description="Null for what has no stage")
    path: str = Field(description="With its leading slash. A league's is under its game's leagues")


class ProfileEventsOut(CamelModel):
    events: list[ProfileEventOut]
    next_cursor: str | None = Field(description="Null on the last page")
