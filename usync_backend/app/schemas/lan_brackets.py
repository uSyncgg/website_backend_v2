from pydantic import AwareDatetime, BaseModel, Field

from app.services.lookups import FormatMeta

# Creating a listed LAN's bracket, by its owner or uSync staff. What an owner gets back isn't the staff
# pass page's response, so nothing added there about a pass order can reach a host by accident.


class LanBracketCreate(BaseModel):
    format: str = Field(
        min_length=1,
        max_length=40,
        description="A format key from /admin/passes/bracket-formats or /brackets/lan-formats",
    )
    best_of: int = Field(ge=1, le=9)
    final_best_of: int | None = Field(
        default=None, ge=1, le=9, description="Elimination formats only; ignored for the others."
    )
    group_count: int | None = Field(
        default=None,
        ge=2,
        le=26,
        description="Groups + Double Elimination only, where it's required: how many groups "
        "(named A to Z).",
    )
    group_best_of: int | None = Field(
        default=None,
        ge=1,
        le=9,
        description="Groups + Double Elimination only, where it's required: the odd best of of "
        "group matches. best_of and final_best_of apply to the double elimination bracket.",
    )
    starts_at: AwareDatetime


class CreatedLanBracketOut(BaseModel):
    public_id: str = Field(
        description="Run at /host/events/{public_id}, public at /brackets/{public_id}."
    )


class LanBracketFormatsOut(BaseModel):
    """Every format a listed LAN's bracket can use, which are more than a hosted event's."""

    formats: list[FormatMeta]
