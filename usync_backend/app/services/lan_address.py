import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from pydantic.alias_generators import to_camel
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from timezonefinder import timezone_at

from app.core import clock
from app.core.errors import Conflict, FieldProblems, InvalidFields, required
from app.models.host_data import Events, LanEvents, PinState
from app.schemas.addresses import PickedAddressFields, PickedMatch
from app.services import address_lookup
from app.services.address_lookup import PROVINCES, AddressMatch, Country
from app.services.event_dates import is_after_last_day, same_local_time

# Where a LAN or convention is held, whether it's listed or hosted: picking the match for its
# address, what publishing or changing it needs, and what's stored. Pages show the city and state and
# the pin. A city entered by hand gets its pin later, from city_pins. The typed and matched addresses
# are only for those who may see_address (event_permissions).

# Events that aren't in person have none of these keys in their form.
FORM_KEYS = frozenset(to_camel(field) for field in PickedAddressFields.model_fields)
MATCH_KEY = "addressMatch"
_ENTERED_KEYS = FORM_KEYS - {MATCH_KEY}


def same_entered(before: Mapping[str, object], now: Mapping[str, object]) -> bool:
    """Whether two saves of a form have the same address, city, state and timezone entered."""

    return all(before.get(key) == now.get(key) for key in _ENTERED_KEYS)


@dataclass(frozen=True)
class _CityByHand:
    """What's entered when an address can't be found."""

    city: str
    state: str
    timezone: str


# Between the city and state in a LAN's location.
_STATE_SEPARATOR = ", "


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
            location=f"{self._place.city}{_STATE_SEPARATOR}{self._place.state}",
            typed_address=self._typed,
            matched_address=match.address if match else None,
            pin_state=pin_state,
            lat=match.latitude if match else None,
            long=match.longitude if match else None,
        )


@dataclass(frozen=True)
class WaitingCity:
    """The city, entered by hand, of a published LAN that has no pin until it's looked up."""

    event_id: uuid.UUID
    city: str
    state: str
    _typed_address: str | None


async def waiting_city(events: ColumnElement[bool], db: AsyncSession) -> WaitingCity | None:
    """
    One of the cities still to look up, if any.

    ::param events which events' LANs count, as a condition on Events
    """

    lan = await db.scalar(
        select(LanEvents)
        .join(LanEvents.event)
        .where(LanEvents.pin_state == "waiting", events)
        # Or one city the search always fails on would keep the others waiting.
        .order_by(func.random())
        .limit(1)
    )
    return _waiting_city(lan) if lan else None


def _waiting_city(lan: LanEvents) -> WaitingCity | None:
    if lan.pin_state != "waiting":
        return None
    city, state = _city_and_state(lan)
    return WaitingCity(lan.event_id, city, state, lan.typed_address)


def _city_and_state(lan: LanEvents) -> tuple[str, str]:
    """An older LAN's place is free text, which may have neither."""

    city, _, state = lan.location.rpartition(_STATE_SEPARATOR)
    return city, state


def city_and_state(lan: LanEvents) -> str | None:
    """
    Such as "Chicago, IL". None for a place that's free text, which can be a whole address that
    only those who run the event may see.
    """

    return lan.location if lan.typed_address is not None else None


def is_in_canada(lan: LanEvents) -> bool:
    """An older LAN's free text counts too: uSync wrote those as "Windsor, ON"."""

    _, state = _city_and_state(lan)
    return state in PROVINCES


class EnteredPlace(TypedDict):
    """Where a published LAN is held, as its form has it. All None for an older one's free text."""

    address: str | None
    city: str | None
    state: str | None


def entered_place(lan: LanEvents) -> EnteredPlace:
    if lan.typed_address is None:
        return {"address": None, "city": None, "state": None}
    city, state = _city_and_state(lan)
    return {"address": lan.typed_address, "city": city, "state": state}


async def settle_city(waiting: WaitingCity, match: AddressMatch | None, db: AsyncSession) -> bool:
    """
    Puts a LAN's pin on its city, or notes that there's no such city. Does nothing if the LAN was
    given another address meanwhile. The caller has locked its event, and commits.

    ::return whether the LAN got a pin
    """

    lan = await db.get_one(LanEvents, waiting.event_id)
    if _waiting_city(lan) != waiting:
        return False
    if match is None:
        lan.pin_state = "city_not_found"
        return False
    lan.pin_state, lan.lat, lan.long = "city", match.latitude, match.longitude
    return True


def pin_is_approximate(lan: LanEvents) -> bool:
    """Whether the LAN has a pin that's only near where it's held, so players don't drive to it."""

    return lan.pin_state in ("approximate_match", "city")


async def pick(reference: str, countries: Collection[Country]) -> PickedMatch:
    """
    The match picked for an address, with its timezone. Refused if it's not found any more. Commit
    or close any database session first, as for any address lookup.

    ::param countries as address_lookup.fetch

    Raises AddressSearchDown.
    """

    match = await address_lookup.fetch(reference, countries)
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


def timezone_of(form: PickedAddressFields) -> str | None:
    """The timezone an event with this form would have, if the form has one yet."""

    return form.address_match.timezone if form.address_match else form.timezone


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


def require_in_person(event: Events) -> None:
    if event.event_type != "lan":
        raise Conflict("Only a LAN or a convention has an address.")


async def start_after_move(
    event: Events,
    address: LanAddress,
    require_moving_start: Callable[[], Awaitable[bool]],
    problems: FieldProblems,
    *,
    given_start: datetime | None = None,
    keeps_last_day: bool = True,
) -> datetime | None:
    """
    When a published LAN starts at a new address, for change_address: at the same local time, unless
    whoever moves it gives another start. Adds to `problems` if it would already have started there
    or would end before the day it starts.

    ::param require_moving_start refuses an account that can't move the start any more, and returns
        whether the event has begun. Only checked in another timezone. Two with the same time of
        day then, such as Detroit's and New York's, count as one
    ::param keeps_last_day False if the last day or the start changes too. The caller then checks
        one against the other, as that isn't a problem with the address
    """

    same_local_start = start_in_timezone(event.starts_at, event.timezone, address.timezone)
    if same_local_start != event.starts_at:
        has_begun = await require_moving_start()
        if given_start is None and not has_begun:
            with problems.gathering():
                _refuse_start_passed_there(same_local_start)
    starts_at = given_start or same_local_start
    if keeps_last_day:
        with problems.gathering():
            _refuse_end_before_start(event, address, starts_at)
    return starts_at


async def change_address(
    event: Events, address: LanAddress, starts_at: datetime | None, db: AsyncSession
) -> LanEvents:
    """
    Moves a published LAN to a new address, with its timezone. The caller has locked the event, and
    commits.

    ::param starts_at from start_after_move
    """

    event.starts_at = starts_at
    event.timezone = address.timezone
    # A merge leaves alone the columns new_lan doesn't set, such as whether uSync sells its passes.
    return await db.merge(address.new_lan(event.id))


def start_in_timezone(
    starts_at: datetime | None, timezone: str | None, new_timezone: str
) -> datetime | None:
    """
    When a LAN would start at an address in another timezone: at the same local time. A start whose
    timezone isn't known stays the same moment, as nobody can say what time of day was meant.
    """

    if starts_at is None or timezone is None:
        return starts_at
    return same_local_time(starts_at, timezone, new_timezone)


def _refuse_start_passed_there(starts_at: datetime | None) -> None:
    if starts_at is not None and starts_at <= clock.now():
        raise InvalidFields.one(
            "address", "In this address's timezone, the event's start has already passed."
        )


def _refuse_end_before_start(
    event: Events, address: LanAddress, starts_at: datetime | None
) -> None:
    if (
        starts_at is not None
        and event.end_date is not None
        and is_after_last_day(event.end_date, address.timezone, starts_at)
    ):
        raise InvalidFields.one(
            "address",
            "In this address's timezone, the event would end before the day it starts.",
        )


def set_free_text(lan: LanEvents, place: str) -> None:
    """Changes the place of a LAN without an address. The caller has locked its event."""

    if lan.typed_address is not None:
        raise Conflict(
            "This LAN's place comes from its address. Search for the new address to change it."
        )
    lan.location = place
