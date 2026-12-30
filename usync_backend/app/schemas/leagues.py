import uuid
from datetime import date
from typing import Annotated

from pydantic import AfterValidator, Field, StringConstraints

from app.models.host_data import Season
from app.schemas.brackets import within_supported_years
from app.schemas.event_drafts import ListedEventFields, ListedFactFields
from app.schemas.league_parents import LeagueType

FirstDay = Annotated[date, AfterValidator(within_supported_years)]


class LeagueFactFields(ListedFactFields):
    """
    ListedFactFields with what only a league has. Hosts can't post leagues, so their form doesn't
    have these.
    """

    team_size: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)] | None
    ) = Field(
        default=None,
        description='Such as "4v4". A league\'s can be more than one size, such as "1v1 - 5v5"',
    )
    seasons: Annotated[list[Season], Field(max_length=4)] | None = Field(
        default=None, description="A league needs these or a start date, and can have both"
    )
    start_date: FirstDay | None = Field(
        default=None,
        description="Only for a league, instead of `startsAt`. Its dates are Eastern unless there's"
        " a `timezone`",
    )
    region: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = Field(
        default=None,
        description='Where a league\'s players can be from, as text, such as "North America"',
    )
    league_type: LeagueType | None = None
    league_parent: uuid.UUID | None = Field(
        default=None, description="The id of the league parent this is a division of, if it is one"
    )


class LeagueFields(LeagueFactFields, ListedEventFields):
    """A new listed event's form with what only a league has."""
