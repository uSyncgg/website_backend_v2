from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.brackets import BracketEntrySource
from app.schemas.staff_passes import StaffPassPossibleDuplicate

# The entrants of a listed LAN's bracket, as whoever runs the LAN sees them. Not the staff pass page's
# (StaffPassEntrantsOut), so nothing added there about a pass order can reach a host by accident.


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
    possible_duplicates: list[StaffPassPossibleDuplicate] = Field(
        description="Entrants with a pass (not left out) bought under a name another entrant "
        "already has, ignoring case."
    )
