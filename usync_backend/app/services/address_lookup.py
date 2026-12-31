import asyncio
import logging
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, NamedTuple

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import ColumnElement, DateTime, func, or_, update
from sqlalchemy.dialects.postgresql import insert
from timezonefinder import timezone_at

from app.core.db import AsyncSessionLocal
from app.core.errors import DomainError
from app.core.settings import required_setting, setting_or
from app.models.address_lookup import AddressLookupSchedule

logger = logging.getLogger(__name__)

# United States and Canadian addresses, found through OpenStreetMap's Nominatim. Nothing outside
# this module knows that, so the service can be swapped.
#
# Its usage policy is binding: https://operations.osmfoundation.org/policies/nominatim/
#
# A lookup can wait seconds for its turn and for the answer. Commit or close any database session
# before calling one, so no transaction stays open meanwhile.

CONTACT_VARIABLE = "NOMINATIM_CONTACT"
# The policy asks that uSync can move to another server without a release.
URL_VARIABLE = "NOMINATIM_URL"
PUBLIC_SERVER = "https://nominatim.openstreetmap.org"

Country = Literal["us", "ca"]
HOSTS_COUNTRIES: tuple[Country, ...] = ("us",)
STAFF_COUNTRIES: tuple[Country, ...] = ("us", "ca")

# Canada's provinces and territories. None shares its two letters with a state, so they tell the
# country too.
PROVINCES = {
    "AB": "Alberta",
    "BC": "British Columbia",
    "MB": "Manitoba",
    "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador",
    "NS": "Nova Scotia",
    "NT": "Northwest Territories",
    "NU": "Nunavut",
    "ON": "Ontario",
    "PE": "Prince Edward Island",
    "QC": "Quebec",
    "SK": "Saskatchewan",
    "YT": "Yukon",
}

MAX_MATCHES = 5
REQUEST_TIMEOUT_SECONDS = 8.0
# Nominatim allows 1 request a second. The rest is room for one request taking longer than the next
# to come back from the database with its turn.
SPACING = timedelta(seconds=1.25)
LONGEST_WAIT = timedelta(seconds=5)
# Nominatim allows a script that runs at regular intervals 4 requests a minute, from all servers
# together.
CITY_INTERVAL = timedelta(seconds=15)
FIRST_RETRY_MINUTES = 1
LONGEST_RETRY_MINUTES = 60

REFERENCE_SEPARATOR = "|"
# A reference is a place's id and house number, then the text that was searched for. OpenStreetMap
# caps a house number at 255 characters, like any value it stores.
_LONGEST_PLACE_IDENTITY = 300

# How precise Nominatim says a place is: streets are 26 and 27.
# https://nominatim.org/release-docs/latest/customize/Ranking/
BUILDING_RANK = 30
# The kinds of place a city's pin can go on. Counties and neighbourhoods can share a city's name.
SETTLEMENTS = frozenset({"city", "town", "village"})

# What the unit is called has to be followed by a number or a single letter, so that "Ste. Genevieve"
# survives. "Fl" isn't here because it's also Florida.
UNIT = re.compile(
    r"""
    [\s,]*
    (?:
        \b(?:suite|ste|unit|apartment|apt|room|rm|floor|building|bldg)\b\.?\s*\#?\s*
        (?:[a-z]?-?\d[\w-]*|[a-z]\b)
        | \#\s*\w[\w-]*
        | \b\d+(?:st|nd|rd|th)\s+floor\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def longest_reference(address_length: int) -> int:
    """How long the reference of a match can be, for an address of at most this length."""

    return _LONGEST_PLACE_IDENTITY + len(REFERENCE_SEPARATOR) + address_length


class _AddressesLeftOut(logging.Filter):
    """
    httpx logs the URL of every request, and a lookup's has the address in it, which can be
    someone's home. The rest of that line stays, and so do httpx's other ones.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_without_address(argument) for argument in record.args)
        return True


def _without_address(argument: object) -> object:
    if isinstance(argument, httpx.URL) and argument.host == httpx.URL(_server()).host:
        return argument.copy_with(query=None)
    return argument


logging.getLogger("httpx").addFilter(_AddressesLeftOut())


class AddressSearchDown(DomainError):
    """The lookup couldn't be done, which says nothing about whether the address exists."""

    status_code = 503

    def __init__(self) -> None:
        super().__init__("The address search is down right now. Please try again later.")


@dataclass(frozen=True)
class AddressMatch:
    """
    ::param reference identifies this match to fetch(). Opaque to everyone else
    ::param address the full address, as the map has it
    ::param state two letters, such as "OH", or a province's, such as "ON"
    ::param exact whether it's a building or venue, not a street, postcode or whole city
    """

    reference: str
    address: str
    city: str
    state: str
    exact: bool
    latitude: float
    longitude: float

    @property
    def timezone(self) -> str:
        """The one an event held there gets."""

        timezone = timezone_at(lng=self.longitude, lat=self.latitude)
        if timezone is None:
            raise ValueError(f"No timezone at {self.latitude}, {self.longitude}")
        return timezone


async def search(address: str, countries: Collection[Country]) -> list[AddressMatch]:
    """
    The best matches for an address, or none if nothing was found, even without its unit.

    ::param countries the only ones to look in: HOSTS_COUNTRIES or STAFF_COUNTRIES

    Raises AddressSearchDown.
    """

    if matches := await _matches(address, countries):
        return matches
    without_unit = UNIT.sub("", address).strip(" ,")
    if not without_unit or without_unit == address:
        return []
    return await _matches(without_unit, countries)


async def fetch(reference: str, countries: Collection[Country]) -> AddressMatch | None:
    """
    The match a search gave this reference to, asked for again. None if there's no such match, or
    not any more.

    ::param countries the ones that search looked in. A match in any other isn't found

    Raises AddressSearchDown.
    """

    _, _, searched_for = reference.partition(REFERENCE_SEPARATOR)
    if not searched_for:
        return None
    matches = await _matches(searched_for, countries)
    return next((match for match in matches if match.reference == reference), None)


async def find_city(city: str, state: str) -> AddressMatch | None:
    """
    The city itself, or None if there's no such city, town or village.

    Only for a background job. Every server together gets one of these lookups each CITY_INTERVAL,
    and fewer while the search is down: they raise AddressSearchDown the rest of the time.

    ::param state two letters, such as "OH", or a province's, such as "ON"

    Raises AddressSearchDown.
    """

    state = state.upper()
    country: Country = "ca" if state in PROVINCES else "us"
    failures = await _claim_city_lookup()
    try:
        found = await _settlements(f"{city}, {PROVINCES.get(state, state)}", state, country)
    except AddressSearchDown:
        await _wait_longer(failures)
        raise
    if failures:
        await _set_schedule(sweeper_failures=0)
    # Nominatim can know the city by another spelling, such as "Saint Louis".
    best = min(found, key=lambda place: place.name.casefold() != city.casefold(), default=None)
    return best.match if best else None


class _Place(BaseModel):
    """The parts uSync uses of a Nominatim result."""

    # Missing for places that aren't OpenStreetMap objects, such as a whole postcode.
    osm_type: str | None = None
    osm_id: int | None = None
    place_rank: int
    category: str
    # What it's called in an address, and its name's key in there: "city", "county", "road"...
    addresstype: str
    lat: float
    lon: float
    display_name: str
    address: dict[str, str]


_places = TypeAdapter(list[_Place])


async def _matches(text: str, countries: Collection[Country]) -> list[AddressMatch]:
    places = await _ask_nominatim(text, countries)
    found = (_match(place, text, countries) for place in places)
    return [match for match in found if match is not None]


class _Settlement(NamedTuple):
    name: str
    match: AddressMatch


async def _settlements(text: str, state: str, country: Country) -> list[_Settlement]:
    """The state's cities, towns and villages among the results, best first."""

    places = await _ask_nominatim(text, [country], {"featureType": "settlement"})
    return [
        _Settlement(place.address.get(place.addresstype, ""), match)
        for place in places
        if place.addresstype in SETTLEMENTS
        and (match := _match(place, text, [country])) is not None
        and match.state == state
    ]


def _match(place: _Place, searched_for: str, countries: Collection[Country]) -> AddressMatch | None:
    """None for a place uSync couldn't show as a city and state, or couldn't tell apart later."""

    parts = place.address
    city = next(
        (
            parts[size]
            for size in ("city", "town", "village", "hamlet", "municipality", "county")
            if size in parts
        ),
        None,
    )
    country, _, state = parts.get("ISO3166-2-lvl4", "").partition("-")
    if city is None or country.lower() not in countries or not state:
        return None
    if place.osm_type is not None and place.osm_id is not None:
        place_id = f"{place.osm_type}/{place.osm_id}"
    elif "postcode" in parts:
        place_id = f"postcode/{parts['postcode']}"
    else:
        return None
    # Nominatim works many US house numbers out from their street, and gives them the street's id.
    # Looking that id up returns the middle of the street, so fetch() has to repeat the search and
    # needs the house number to tell the results apart.
    identity = f"{place_id}/{parts.get('house_number', '')}"
    return AddressMatch(
        reference=f"{identity}{REFERENCE_SEPARATOR}{searched_for}",
        address=place.display_name,
        city=city,
        state=state,
        exact=_is_building_or_venue(place),
        latitude=place.lat,
        longitude=place.lon,
    )


def _is_building_or_venue(place: _Place) -> bool:
    # A house number worked out from its street comes with the street's own rank.
    if "house_number" in place.address:
        return True
    # Bus stops, junctions and some stretches of land share the rank of buildings and venues.
    return place.place_rank >= BUILDING_RANK and place.category not in ("highway", "landuse")


def _server() -> str:
    return setting_or(URL_VARIABLE, PUBLIC_SERVER).rstrip("/")


async def _ask_nominatim(
    text: str, countries: Collection[Country], filters: Mapping[str, str] | None = None
) -> list[_Place]:
    parameters = {
        "q": text,
        "format": "jsonv2",
        "addressdetails": "1",
        "countrycodes": ",".join(countries),
        "limit": str(MAX_MATCHES),
        "accept-language": "en",
        **(filters or {}),
    }
    await _wait_for_turn()
    user_agent = f"uSync (https://www.usync.gg; {required_setting(CONTACT_VARIABLE)})"
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{_server()}/search", params=parameters, headers={"User-Agent": user_agent}
            )
        response.raise_for_status()
        return _places.validate_json(response.content)
    except (httpx.HTTPError, ValidationError) as error:
        raise AddressSearchDown from error


# ---- the schedule every server shares ---------------------------------------------------------


# Not now(), which is when the transaction started, before any wait for the row.
_CURRENT = func.clock_timestamp(type_=DateTime(timezone=True))


class _Claimed(NamedTuple):
    next_request_at: datetime
    failures: int
    at: datetime


async def _claim(
    first: Mapping[str, ColumnElement[datetime]],
    later: Mapping[str, ColumnElement[datetime]],
    *,
    when: ColumnElement[bool],
) -> _Claimed | None:
    """
    Takes a turn on the schedule, for this server alone. None if the schedule isn't at `when`.

    ::param first the columns that take the very first turn, when the row doesn't exist yet
    ::param later the columns that take any other
    """

    schedule = AddressLookupSchedule
    claim = (
        insert(schedule)
        .values(first)
        .on_conflict_do_update(index_elements=[schedule.id], set_=later, where=when)
        .returning(schedule.next_request_at, schedule.sweeper_failures, _CURRENT)
    )
    async with AsyncSessionLocal.begin() as db:
        claimed = (await db.execute(claim)).tuples().one_or_none()
    return _Claimed(*claimed) if claimed else None


async def _wait_for_turn() -> None:
    """
    Takes the next free turn, and returns when it comes. Raises AddressSearchDown, without taking a
    turn, if that's too far off.
    """

    next_request_at = AddressLookupSchedule.next_request_at
    claimed = await _claim(
        {"next_request_at": _CURRENT + SPACING},
        {"next_request_at": func.greatest(next_request_at, _CURRENT) + SPACING},
        when=next_request_at <= _CURRENT + LONGEST_WAIT,
    )
    if claimed is None:
        raise AddressSearchDown
    wait = claimed.next_request_at - SPACING - claimed.at
    await asyncio.sleep(max(wait.total_seconds(), 0))


async def _claim_city_lookup() -> int:
    """
    Takes the next turn to look a city up. Raises AddressSearchDown if it's too soon for one.

    ::return how many of them in a row have failed
    """

    next_try_at = AddressLookupSchedule.sweeper_next_try_at
    turn = {"sweeper_next_try_at": _CURRENT + CITY_INTERVAL}
    claimed = await _claim(turn, turn, when=or_(next_try_at.is_(None), next_try_at <= _CURRENT))
    if claimed is None:
        raise AddressSearchDown
    return claimed.failures


async def _wait_longer(failures: int) -> None:
    minutes = min(FIRST_RETRY_MINUTES * 2**failures, LONGEST_RETRY_MINUTES)
    logger.warning("The address search is down. Trying a city again in %d minute(s).", minutes)
    await _set_schedule(
        sweeper_failures=failures + 1,
        sweeper_next_try_at=_CURRENT + timedelta(minutes=minutes),
    )


async def _set_schedule(**values: int | ColumnElement[datetime]) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(update(AddressLookupSchedule).values(**values))
