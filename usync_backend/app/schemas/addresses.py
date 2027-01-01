from typing import Annotated
from zoneinfo import available_timezones

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from app.schemas.brackets import CamelModel, EventFields
from app.services.address_lookup import PROVINCES, longest_reference

MAX_ADDRESS_LENGTH = 300

TypedAddress = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_ADDRESS_LENGTH)
]

# "localtime" is the server's own setting. Postgres doesn't know it, and stores the others.
# The tzdata package is a dependency for this: a server's own list can lack the older names some
# browsers still give, such as America/Indianapolis.
TIMEZONES = frozenset(available_timezones() - {"localtime"})
# With the capital and the territories, as the address search has them.
# fmt: off
STATES = frozenset([
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC", "AS", "GU", "MP", "PR", "VI",
])
# fmt: on


def _known_timezone(timezone: str) -> str:
    if timezone not in TIMEZONES:
        raise ValueError("Pick a timezone, such as America/New_York.")
    return timezone


def _known_state(state: str) -> str:
    if state not in STATES:
        raise ValueError("Pick a state, such as OH.")
    return state


def _known_state_or_province(state: str) -> str:
    if state not in STATES and state not in PROVINCES:
        raise ValueError("Pick a state or province, such as OH or ON.")
    return state


Timezone = Annotated[str, AfterValidator(_known_timezone)]
State = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True), AfterValidator(_known_state)
]
# Only for uSync staff: hosts post in the United States.
StateOrProvince = Annotated[
    str,
    StringConstraints(strip_whitespace=True, to_upper=True),
    AfterValidator(_known_state_or_province),
]
# Everyone sees the city, so no digits or commas: a street address doesn't belong in it. It can be
# blank, like an address in a form.
City = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=100, pattern=r"^[^\d,\r\n\t]*$")
]

MatchIsExact = Annotated[
    bool,
    Field(description="Whether it's a building or venue. If not, its pin is shown as approximate."),
]


class AddressSearchIn(BaseModel):
    address: TypedAddress


class AddressMatchOut(BaseModel):
    """`reference` is what to send back when this match is picked. It has no other meaning."""

    model_config = ConfigDict(from_attributes=True)

    reference: str
    address: str
    city: str
    state: str
    exact: MatchIsExact
    timezone: str = Field(description="The one the event gets if this match is picked")


class AddressMatchesOut(BaseModel):
    matches: list[AddressMatchOut]


# An AddressMatchOut's.
MatchReference = Annotated[
    str, Field(min_length=1, max_length=longest_reference(MAX_ADDRESS_LENGTH))
]


class AddressPickIn(EventFields):
    """
    The match a host picked for an address. Anything else is refused, coordinates and timezone
    included: those only come from the lookup.
    """

    model_config = ConfigDict(extra="forbid")

    address: TypedAddress = Field(description="What the host typed and searched for")
    reference: MatchReference = Field(
        description="The picked match's `reference`, from POST /addresses/search"
    )


class PickedMatch(CamelModel):
    """A match as the lookup gave it when it was picked, kept so that it's never asked for again."""

    address: str
    city: str
    state: str
    exact: MatchIsExact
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
    # Entered by hand when the address can't be found. A picked match has its own, and wins. A
    # listed tournament has no address, but uses the timezone for its last day.
    city: City | None = None
    state: State | None = None
    timezone: Timezone | None = None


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
