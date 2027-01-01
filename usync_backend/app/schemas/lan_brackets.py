from pydantic import BaseModel, Field

from app.services.lookups import FormatMeta

# Creating a listed LAN's bracket, as its owner does. Not the staff pass page's responses, so nothing
# added there about a pass order can reach a host by accident.


class CreatedLanBracketOut(BaseModel):
    public_id: str = Field(
        description="Run at /host/events/{public_id}, public at /brackets/{public_id}."
    )


class LanBracketFormatsOut(BaseModel):
    """Every format a listed LAN's bracket can use, which are more than a hosted event's."""

    formats: list[FormatMeta]
