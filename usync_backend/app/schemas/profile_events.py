from typing import Literal

from pydantic import Field

from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import DraftEventType
from app.schemas.event_rows import EventRowOut
from app.services.stage_names import ListedStage, Stage

# What a host can run that isn't an event.
OwnTableType = Literal["league_parent", "wager", "head-to-head"]


class ProfileEventOut(EventRowOut):
    event_type: DraftEventType | OwnTableType = Field(
        description="A League Parent's page is under its game's leagues, and a platform's under its"
        " game's wagers or head-to-head"
    )
    bracket_public_id: str | None = Field(
        description="A hosted event's id, for its Bracket Page. Null for a listed event, even a LAN"
        " with a bracket"
    )
    stage: Stage | ListedStage | None = Field(
        description="Null for a League Parent or platform, which has no dates either"
    )


class ProfileEventsOut(CamelModel):
    events: list[ProfileEventOut]
    next_cursor: str | None = Field(description="Null on the last page")
