from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

from app.models.brackets import BracketEntrySource

# The entrants of a listed LAN's bracket, as whoever runs the LAN sees them. Not the staff pass page's
# (StaffPassEntrantsOut), so nothing added there about a pass order can reach a host by accident. What
# is sent to change them is the same for both.


class PossibleDuplicate(BaseModel):
    """A pass order entrant bought under a name another entrant already had (numbered on entry)."""

    entrant_id: UUID = Field(description='The pass order entrant, e.g. "Alpha (2)".')
    duplicate_of: str = Field(description='The other entrant\'s current name, e.g. "Alpha".')


class LanEntrantOut(BaseModel):
    id: UUID = Field(description="The bracket entry's id, as in the event's seeds.")
    source: BracketEntrySource = Field(
        description='"pass_order" if it bought a pass, "hand_added" if it was added by hand.'
    )
    name: str = Field(description="The entrant's current team name.")
    purchased_name: str | None = Field(
        description="The team name on its pass, as bought. Null if it was added by hand."
    )
    gamertags: list[str]
    excluded: bool = Field(description="Left out of the bracket, without a refund.")


class LanEntrantsOut(BaseModel):
    """Brought in line with the LAN's paid passes first, while the bracket is a draft."""

    status: Literal["draft", "published", "complete"] = Field(
        description="The bracket's. Entrants only change while it's a \"draft\", which it is before "
        "any seeding is saved too."
    )
    team_size: int = Field(description="Players per team, from the LAN's team passes.")
    entrants: list[LanEntrantOut] = Field(
        description="In registration order: those with a pass by payment time, the others by when "
        "they were added."
    )
    possible_duplicates: list[PossibleDuplicate] = Field(
        description="Entrants with a pass (not left out) bought under a name another entrant "
        "already has, ignoring case."
    )


EntrantName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
# Blank gamertags (empty form inputs) are dropped.
Gamertag = Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)]


class LanEntrantAdd(BaseModel):
    """A team added by hand, for one that paid the LAN outside uSync."""

    name: EntrantName
    gamertags: list[Gamertag] = Field(
        default_factory=list, description="Optional, up to the bracket's team size."
    )


class LanEntrantChange(BaseModel):
    """
    An edit to an entrant. Only the fields sent change; the pass order is never written to.
    """

    name: EntrantName | None = None
    gamertags: list[Gamertag] | None = Field(
        default=None, description="Replaces the gamertags; up to the bracket's team size."
    )
    excluded: bool | None = Field(
        default=None,
        description="Pass order entrants only: true keeps it out of the bracket, without a "
        "refund; false puts it back.",
    )
