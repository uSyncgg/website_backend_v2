import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import Body
from pydantic import Field, PlainValidator, StringConstraints

from app.models.host_data import PrizeBasis, Region, Season
from app.schemas.addresses import PickedAddressFields
from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import DraftEventType
from app.schemas.event_images import OwnImagesOut
from app.schemas.form_reading import ReadForm, RefusesUnknownKeys, read_form
from app.schemas.league_parents import LeagueType
from app.schemas.staff_listings import ListingFields
from app.services.stage_names import ListedStage


class ListingEditForm(ListingFields, RefusesUnknownKeys):
    """
    What to change of a listed event. A field that isn't sent stays as it is, and null empties it.
    Its type and URL can't change, so they're refused like any other key it doesn't know.
    """

    known_fields = ListingFields


def _read_listing_edit(sent: dict[str, object]) -> ReadForm[ListingEditForm]:
    return read_form(ListingEditForm, sent)


# So a value outside its limits is reported with the form's other problems.
SentListingEdit = Annotated[
    ReadForm[ListingEditForm],
    PlainValidator(_read_listing_edit, json_schema_input_type=ListingEditForm),
    Body(),
]


# ListingFields comes first, so a province is still a state.
class PickedPlaceFields(ListingFields, PickedAddressFields):
    """Where a LAN moves to, with the match looked up by its reference."""


class ListingValues(CamelModel):
    """
    A listed event as it is now, in the fields of ListingEditForm, and what its address became. An
    older one can have values the form doesn't take any more.
    """

    name: str | None
    description: str
    starts_at: datetime | None
    end_date: date | None
    timezone: str | None
    game: str | None = Field(description="Its key. Null for a convention")
    team_size: str | None
    external_url: str | None
    entry_fee_cents: int | None
    prize_cents: int | None
    prize_basis: PrizeBasis | None
    details: list[str]
    fee_details: list[str]
    verified: bool = Field(description="Its host's, if it has a host")
    seo_title: str | None
    seo_description: str | None
    # Only a LAN or convention has these.
    address: str | None = Field(description="Null for an older LAN too, whose place is only text")
    city: str | None
    state: str | None
    location: str | None = Field(description="As its page shows it")
    matched_address: str | None = Field(
        description="The match picked for `address`. Null if its city was entered by hand"
    )
    # Only a tournament has these.
    game_title: str | None
    game_mode: str | None
    platform: str | None
    best_of: int | None
    regions: list[Region]
    skills: list[str]
    # Only a league has these. Its start is a day, so its `starts_at` is null.
    seasons: list[Season]
    season_text: str | None = Field(
        description="An older league's text for when it runs. Picking seasons or a start date"
        " removes it"
    )
    start_date: date | None = Field(
        description="A seasonal league's last season's too, which its page no longer shows"
    )
    region: str | None
    league_type: LeagueType | None
    league_parent: uuid.UUID | None = Field(description="Only uSync staff can change it")


class ListingToEditOut(OwnImagesOut, ListingValues):
    """What there is to edit of a listed event, and what to know before changing it."""

    id: uuid.UUID
    event_type: DraftEventType
    path: str
    stage: ListedStage
    has_owner: bool = Field(description="Its owner is told about every staff change")
    has_host: bool = Field(description="Its host decides whether it's verified")
    has_staff_built_bracket: bool = Field(description="Its game and team size can't change then")
    paid_passes: int = Field(description="Passes people have paid for and not had refunded")


class OwnListingToEditOut(ListingToEditOut):
    """What an event's owner sees of it before they change it."""

    league_parent_name: str | None = Field(description="Null unless it's a league in one")
    between_seasons: bool = Field(
        description="Whether a seasonal league's dates are the last season's. The next season needs"
        " both a start and a last day"
    )
    cant_move_start_reason: str | None = Field(description="Null while its owner can move it")


ListingSearch = Annotated[
    str,
    # Postgres can't look for a null character.
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00]*$"),
]


class FoundListingOut(CamelModel):
    id: uuid.UUID
    name: str
    event_type: DraftEventType
    game: str | None = Field(description="Null for a convention")
    path: str
    stage: ListedStage
    date: str | None = Field(description="Null for a league without dates")
    location: str | None = Field(description="Null unless it's a LAN or convention")
    has_owner: bool


class FoundListingsOut(CamelModel):
    events: list[FoundListingOut]
