from uuid import UUID

from pydantic import BaseModel, Field

# Building the playoff bracket of a Groups + Double Elimination event from its group standings, for
# whoever runs it and uSync staff.


class PlayoffStandingsRow(BaseModel):
    """One entrant's line in its group's final standings."""

    id: UUID = Field(description="The bracket entry's id.")
    place: int = Field(description="1-based, shared by tied entrants.")
    played: int
    wins: int
    losses: int
    diff: int = Field(description="Maps won minus maps lost.")
    tied: bool = Field(description="The tiebreakers can't split it from the others in its place.")


class PlayoffGroup(BaseModel):
    name: str = Field(description='"A", "B", ...')
    standings: list[PlayoffStandingsRow] = Field(
        description="In ranked order; tied entrants in group order."
    )


class PlayoffTie(BaseModel):
    """
    Entrants the rules can't order. They may swap among the seeds they hold in the proposal
    (in winners, losers or both); nothing else may move.
    """

    entrants: list[UUID] = Field(description="In the order the proposal seeds them.")
    group: str | None = Field(
        description='The group they tie in, e.g. "A". Null for entrants of different groups with '
        "the same place, record and map diff."
    )
    place: int = Field(description="The group place they tie for (the first place of the tie).")


class PlayoffRematchOut(BaseModel):
    """Two entrants of the same group who meet in winners round 1."""

    entrants: list[UUID] = Field(description="The match's two entrants, the better seed first.")
    group: str = Field(description='The group they met in, e.g. "A".')


class PlayoffPreviewOut(BaseModel):
    """
    The proposed playoff seeding of a Groups + Double Elimination bracket, from its final group
    standings.
    """

    groups: list[PlayoffGroup]
    winners: list[UUID] = Field(
        description="Winners bracket seeds, seed 1 first: every entrant but each group's bottom "
        "one, by group place, then record, then map diff, with same-group entrants kept apart in "
        "winners round 1 where the places allow."
    )
    losers: list[UUID] = Field(
        description="Losers bracket seeds, seed 1 first: each group's bottom entrant, by record "
        "then map diff. Seed 1 meets the lowest seed dropping from winners round 1, or the bye."
    )
    ties: list[PlayoffTie] = Field(
        description="Every tie the rules can't break: within a group first, then across groups."
    )
    rematches: list[PlayoffRematchOut] = Field(
        description="The proposal's winners round 1 matches between entrants of the same group, "
        "in match order (only when the places don't allow keeping them apart)."
    )


class PlayoffBuild(BaseModel):
    """
    The playoff seeding whoever runs the event confirms: the preview's lists, with tied entrants (see its `ties`)
    in the order they were settled. Nothing else may move.
    """

    winners: list[UUID] = Field(description="Winners bracket seeds, seed 1 first.")
    losers: list[UUID] = Field(description="Losers bracket seeds, seed 1 first.")


class PlayoffCheckOut(BaseModel):
    """What a playoff seeding that's being settled would lead to, before they confirm it."""

    rematches: list[PlayoffRematchOut] = Field(
        description="Its winners round 1 matches between entrants of the same group, in match "
        "order. A warning only: building with them is allowed."
    )
