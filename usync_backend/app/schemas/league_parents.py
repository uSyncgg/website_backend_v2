import uuid
from typing import Annotated, Literal

from fastapi import Body
from pydantic import ConfigDict, PlainValidator, StringConstraints

from app.schemas.brackets import CamelModel, EventFields, EventName, GameKey
from app.schemas.form_reading import ReadForm, read_form

LeagueType = Literal["standard", "high_school", "collegiate"]
SeoTitle = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
SeoDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class LeagueParentForm(EventFields):
    """
    What uSync staff fill in for a League Parent. A new one needs a name, game and league type. An
    edit keeps what it doesn't send. A key it doesn't know is refused, so nobody thinks they changed
    the URL.
    """

    model_config = ConfigDict(extra="forbid")

    name: EventName | None = None
    game: GameKey | None = None
    league_type: LeagueType | None = None
    verified: bool | None = None
    seo_title: SeoTitle | None = None
    seo_description: SeoDescription | None = None


def _read_league_parent_form(sent: dict[str, object]) -> ReadForm[LeagueParentForm]:
    return read_form(LeagueParentForm, sent)


# So a value outside its limits is reported with the form's other problems. The API description still
# shows the form and its limits.
SentLeagueParentForm = Annotated[
    ReadForm[LeagueParentForm],
    PlainValidator(_read_league_parent_form, json_schema_input_type=LeagueParentForm),
    Body(),
]


class LeagueParentOut(CamelModel):
    id: uuid.UUID
    name: str
    # Its name, not the key the form takes.
    game: str
    league_type: LeagueType
    verified: bool
    path: str
    # Null if staff haven't written any.
    seo_title: str | None
    seo_description: str | None
    # As its page shows them, so uSync's defaults if it has none of its own.
    banner_img: str
    header_img: str
