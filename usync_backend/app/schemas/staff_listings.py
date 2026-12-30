from typing import Annotated

from fastapi import Body
from pydantic import Field, PlainValidator, StringConstraints

from app.schemas.addresses import MatchReference, StateOrProvince
from app.schemas.event_drafts import PickedListedFields
from app.schemas.form_reading import ReadForm, RefusesUnknownKeys, read_form
from app.schemas.leagues import LeagueFactFields, LeagueFields

Bullet = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Bullets = Annotated[list[Bullet], Field(max_length=20)]


class ListingFields(LeagueFactFields):
    """Everything about a listed event that uSync staff can post and edit. Unset fields are missing."""

    reference: MatchReference | None = Field(
        default=None,
        description="The match picked for `address`, from POST /admin/addresses/search. Without one,"
        " the city, state and timezone are entered by hand",
    )
    state: StateOrProvince | None = Field(
        default=None, description="Two letters, of a state or a Canadian province"
    )
    details: Bullets | None = Field(
        default=None, description="Shown instead of the description and team size"
    )
    fee_details: Bullets | None = Field(
        default=None,
        description="Shown instead of the entry fee and prize. Needed for a league, or if there's no"
        " entry fee",
    )
    verified: bool | None = Field(default=None, description="Not verified unless it's true")
    seo_title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = (
        Field(default=None, description="Built from the event if it's blank")
    )
    seo_description: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None
    ) = Field(default=None, description="Built from the event if it's blank")


# ListingFields comes first, so its state wins and can be a province, and its team size wins and can
# be a league's.
class StaffListingFields(ListingFields, LeagueFields):
    """What uSync staff fill in to post a listed event."""

    allow_duplicate: bool | None = Field(
        default=None,
        description="Post it even if an event with the same name, game and type is listed",
    )


# StaffListingFields comes first, as ListingFields does in it.
class PickedStaffListingFields(StaffListingFields, PickedListedFields):
    """StaffListingFields with the match looked up by its reference."""


class StaffListingForm(StaffListingFields, RefusesUnknownKeys):
    """A key it doesn't know is refused, so a typo can't leave something out of the event."""

    known_fields = StaffListingFields


def _read_staff_listing(sent: dict[str, object]) -> ReadForm[StaffListingForm]:
    return read_form(StaffListingForm, sent)


# So a value outside its limits is reported with the form's other problems.
SentStaffListing = Annotated[
    ReadForm[StaffListingForm],
    PlainValidator(_read_staff_listing, json_schema_input_type=StaffListingForm),
    Body(),
]
