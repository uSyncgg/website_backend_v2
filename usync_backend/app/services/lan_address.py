import uuid
from dataclasses import dataclass

from timezonefinder import timezone_at

from app.core.errors import FieldProblems, InvalidFields, required
from app.models.host_data import LanEvents, PinState
from app.schemas.addresses import PickedAddressFields, PickedMatch
from app.services import address_lookup

# Where a LAN or convention is held, whether it's listed or hosted: picking the match for its
# address, what publishing it needs, and what's stored. Pages show the city and state and the pin.
# A city entered by hand gets its pin later, from city_pins. The typed and matched addresses are only
# for those who may see_address (event_permissions).

# The keys of PickedAddressFields. Events that aren't in person have none of them.
MATCH_KEY = "addressMatch"
FORM_KEYS = frozenset({"address", "city", "state", "timezone", MATCH_KEY})


@dataclass(frozen=True)
class _CityByHand:
    """What a host enters when their address can't be found."""

    city: str
    state: str
    timezone: str


@dataclass(frozen=True)
class LanAddress:
    """An address ready for a LAN, with its picked match or the city entered by hand."""

    _typed: str
    _place: PickedMatch | _CityByHand

    @property
    def timezone(self) -> str:
        return self._place.timezone

    def new_lan(self, event_id: uuid.UUID) -> LanEvents:
        """The new LAN's lan_events row. Its event has to be given the timezone too."""

        match = self._place if isinstance(self._place, PickedMatch) else None
        pin_state: PinState = "waiting"
        if match:
            pin_state = "exact" if match.exact else "approximate_match"
        return LanEvents(
            event_id=event_id,
            location=f"{self._place.city}, {self._place.state}",
            typed_address=self._typed,
            matched_address=match.address if match else None,
            pin_state=pin_state,
            lat=match.latitude if match else None,
            long=match.longitude if match else None,
        )


def pin_is_approximate(lan: LanEvents) -> bool:
    """Whether the LAN has a pin that's only near where it's held, so players don't drive to it."""

    return lan.pin_state in ("approximate_match", "city")


async def pick(reference: str) -> PickedMatch:
    """
    The match a host picked, with its timezone. Refused if it's not found any more. Commit or close
    any database session first, as for any address lookup.

    Raises AddressSearchDown.
    """

    match = await address_lookup.fetch(reference)
    if match is None:
        raise InvalidFields.one(
            "reference", "That address can't be found any more. Search for it again."
        )
    timezone = timezone_at(lng=match.longitude, lat=match.latitude)
    if timezone is None:
        raise ValueError(f"No timezone at {match.latitude}, {match.longitude}")
    return PickedMatch(
        address=match.address,
        city=match.city,
        state=match.state,
        exact=match.exact,
        latitude=match.latitude,
        longitude=match.longitude,
        timezone=timezone,
    )


def address_to_publish(form: PickedAddressFields) -> LanAddress:
    """
    A LAN's address from its form. Refused if it's missing, or has neither a picked match nor a
    city, state and timezone entered by hand.
    """

    problems = FieldProblems()
    with problems.gathering():
        typed = required(form.address or None, "address", "Add where the event is held.")
    # A timezone alone doesn't count: a form can fill it in from the host's browser.
    if not (form.address_match or form.city or form.state):
        if form.address:
            problems.add(
                "address",
                "Search for the address and pick one of the matches,"
                " or enter its city, state and timezone.",
            )
        raise problems.refusal()
    with problems.gathering():
        place = form.address_match or _city_by_hand(form)
    problems.raise_if_any()
    return LanAddress(typed, place)


def _city_by_hand(form: PickedAddressFields) -> _CityByHand:
    problems = FieldProblems()
    with problems.gathering():
        city = required(form.city or None, "city", "Add the city.")
    with problems.gathering():
        state = required(form.state, "state", "Pick the state.")
    with problems.gathering():
        timezone = required(form.timezone, "timezone", "Pick the timezone.")
    problems.raise_if_any()
    return _CityByHand(city, state, timezone)
