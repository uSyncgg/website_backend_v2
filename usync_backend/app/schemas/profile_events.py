from pydantic import Field

from app.schemas.brackets import CamelModel
from app.schemas.event_rows import EventRowOut
from app.services.stage_names import ListedStage, Stage


class ProfileEventOut(EventRowOut):
    bracket_public_id: str | None = Field(
        description="A hosted event's id, for its Bracket Page. Null for a listed event, even a LAN"
        " with a bracket"
    )
    # Every event has one, but League Parents and platforms, which come later, don't.
    stage: Stage | ListedStage | None = Field(description="Null for what has no stage")


class ProfileEventsOut(CamelModel):
    events: list[ProfileEventOut]
    next_cursor: str | None = Field(description="Null on the last page")
