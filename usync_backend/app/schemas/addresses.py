from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.schemas.brackets import CamelModel, EventFields

MAX_ADDRESS_LENGTH = 300

TypedAddress = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_ADDRESS_LENGTH)
]


class AddressSearchIn(BaseModel):
    address: TypedAddress


class AddressMatchOut(BaseModel):
    """`reference` is what to send back when the host picks this match. It has no other meaning."""

    model_config = ConfigDict(from_attributes=True)

    reference: str
    address: str
    city: str
    state: str


class AddressMatchesOut(BaseModel):
    matches: list[AddressMatchOut]


class AddressPickIn(EventFields):
    """
    The match a host picked for an address. Anything else is refused, coordinates and timezone
    included: those only come from the lookup.
    """

    model_config = ConfigDict(extra="forbid")

    address: TypedAddress = Field(description="What the host typed and searched for")
    # Holds the address that was searched for, so it can be longer than one.
    reference: str = Field(
        min_length=1,
        max_length=MAX_ADDRESS_LENGTH + 200,
        description="The picked match's `reference`, from POST /addresses/search",
    )


class PickedMatch(CamelModel):
    """A match as the lookup gave it when it was picked, kept so that it's never asked for again."""

    address: str
    city: str
    state: str
    latitude: float
    longitude: float
    timezone: str


class AddressFields(EventFields):
    """Where a LAN or convention is held, in an event's form."""

    # Can be blank, unlike in a search: a host may empty the field and carry on later.
    address: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_ADDRESS_LENGTH)]
        | None
    ) = None


class PickedAddressFields(AddressFields):
    """
    AddressFields with the match picked for the address. No form takes the match itself, only
    AddressPickIn.
    """

    address_match: PickedMatch | None = None


class EventAddressOut(CamelModel):
    """Both null for an event with no address, such as an online one or an older LAN."""

    address: str | None = Field(description="As the host typed it")
    matched_address: str | None = Field(description="The match they picked for it")
