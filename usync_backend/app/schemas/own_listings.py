from typing import Literal

from pydantic import Field

from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import DraftEventType
from app.schemas.event_rows import EventRowOut
from app.services.stage_names import ListedStage

# "finished" is Completed and Cancelled ones.
ListedGroup = Literal["current", "finished"]


class OwnListingOut(EventRowOut):
    event_type: DraftEventType
    stage: ListedStage
    paid_passes: int = Field(
        description="How many are paid and not refunded. uSync staff refund them if it's cancelled"
    )
    can_edit: bool
    can_convert: bool = Field(description="To a hosted event")
    cant_convert_reason: str | None = Field(
        description="Set for a LAN that could convert but for its passes or staff-built bracket."
        " Null for any other event that can't"
    )
    can_cancel: bool
    can_delete: bool
    bracket_id: str | None = Field(
        description="A LAN's bracket, which its owner runs at /host/events/{bracket_id}"
    )
    can_create_bracket: bool = Field(
        description="A LAN with a team pass and no bracket yet, by POST /events/{id}/bracket"
    )


class OwnListingsOut(CamelModel):
    events: list[OwnListingOut]
    next_cursor: str | None = Field(description="Null on the last page")
