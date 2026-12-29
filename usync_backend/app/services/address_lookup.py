import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import DateTime, func
from sqlalchemy.dialects.postgresql import insert

from app.core.db import AsyncSessionLocal
from app.core.errors import DomainError
from app.core.settings import required_setting, setting_or
from app.models.address_lookup import AddressLookupSchedule

# United States addresses, found through OpenStreetMap's Nominatim. Nothing outside this module
# knows that, so the service can be swapped.
#
# Its usage policy is binding: https://operations.osmfoundation.org/policies/nominatim/
#
# A lookup can wait seconds for its turn and for the answer. Commit or close any database session
# before calling one, so no transaction stays open meanwhile.

CONTACT_VARIABLE = "NOMINATIM_CONTACT"
# The policy asks that uSync can move to another server without a release.
URL_VARIABLE = "NOMINATIM_URL"
PUBLIC_SERVER = "https://nominatim.openstreetmap.org"

MAX_MATCHES = 5
REQUEST_TIMEOUT_SECONDS = 8.0
# Nominatim allows 1 request a second. The rest is room for one request taking longer than the next
# to come back from the database with its turn.
SPACING = timedelta(seconds=1.25)
LONGEST_WAIT = timedelta(seconds=5)

REFERENCE_SEPARATOR = "|"

# How precise Nominatim says a place is: streets are 26 and 27.
# https://nominatim.org/release-docs/latest/customize/Ranking/
BUILDING_RANK = 30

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
    ::param state two letters, such as "OH"
    ::param exact whether it's a building or venue, not a street, postcode or whole city
    """

    reference: str
    address: str
    city: str
    state: str
    exact: bool
    latitude: float
    longitude: float


async def search(address: str) -> list[AddressMatch]:
    """
    The best matches for an address, or none if nothing was found, even without its unit.

    Raises AddressSearchDown.
    """

    if matches := await _matches(address):
        return matches
    without_unit = UNIT.sub("", address).strip(" ,")
    if not without_unit or without_unit == address:
        return []
    return await _matches(without_unit)


async def fetch(reference: str) -> AddressMatch | None:
    """
    The match a search gave this reference to, asked for again. None if there's no such match, or
    not any more.

    Raises AddressSearchDown.
    """

    _, _, searched_for = reference.partition(REFERENCE_SEPARATOR)
    if not searched_for:
        return None
    matches = await _matches(searched_for)
    return next((match for match in matches if match.reference == reference), None)


async def find_city(city: str, state: str) -> AddressMatch | None:
    """
    The city itself, or None if it's unknown.

    ::param state two letters, such as "OH"

    Raises AddressSearchDown.
    """

    matches = await _matches(f"{city}, {state}", only_settlements=True)
    return next((match for match in matches if match.state == state.upper()), None)


class _Place(BaseModel):
    """The parts uSync uses of a Nominatim result."""

    # Missing for places that aren't OpenStreetMap objects, such as a whole postcode.
    osm_type: str | None = None
    osm_id: int | None = None
    place_rank: int
    category: str
    lat: float
    lon: float
    display_name: str
    address: dict[str, str]


_places = TypeAdapter(list[_Place])


async def _matches(text: str, *, only_settlements: bool = False) -> list[AddressMatch]:
    parameters = {
        "q": text,
        "format": "jsonv2",
        "addressdetails": "1",
        "countrycodes": "us",
        "limit": str(MAX_MATCHES),
        "accept-language": "en",
    }
    if only_settlements:
        parameters["featureType"] = "settlement"
    found = (_match(place, text) for place in await _ask_nominatim(parameters))
    return [match for match in found if match is not None]


def _match(place: _Place, searched_for: str) -> AddressMatch | None:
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
    if city is None or country != "US" or not state:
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


async def _ask_nominatim(parameters: dict[str, str]) -> list[_Place]:
    await _wait_for_turn()
    server = setting_or(URL_VARIABLE, PUBLIC_SERVER).rstrip("/")
    user_agent = f"uSync (https://www.usync.gg; {required_setting(CONTACT_VARIABLE)})"
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{server}/search", params=parameters, headers={"User-Agent": user_agent}
            )
        response.raise_for_status()
        return _places.validate_json(response.content)
    except (httpx.HTTPError, ValidationError) as error:
        raise AddressSearchDown from error


async def _wait_for_turn() -> None:
    """
    Takes the next free turn on the schedule every server shares, and returns when it comes. Raises
    AddressSearchDown, without taking a turn, if that's too far off.
    """

    schedule = AddressLookupSchedule
    # Not now(), which is when the transaction started, before any wait for the row.
    current = func.clock_timestamp(type_=DateTime(timezone=True))
    claim = (
        insert(schedule)
        .values(next_request_at=current + SPACING)
        .on_conflict_do_update(
            index_elements=[schedule.id],
            set_={"next_request_at": func.greatest(schedule.next_request_at, current) + SPACING},
            where=schedule.next_request_at <= current + LONGEST_WAIT,
        )
        .returning(schedule.next_request_at, current)
    )
    async with AsyncSessionLocal.begin() as db:
        claimed: tuple[datetime, datetime] | None = (await db.execute(claim)).tuples().one_or_none()
    if claimed is None:
        raise AddressSearchDown
    next_request_at, claimed_at = claimed
    wait = next_request_at - SPACING - claimed_at
    await asyncio.sleep(max(wait.total_seconds(), 0))
