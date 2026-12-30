import time
from collections.abc import Awaitable, Callable
from typing import TypedDict

import httpx

from tests.support.outside_request import OutsideRequest, OutsideResponse


class Place(TypedDict):
    """A search result as Nominatim's jsonv2 format sends it, without the parts uSync ignores."""

    # Null for places that aren't OpenStreetMap objects, such as a whole postcode.
    osm_type: str | None
    osm_id: int | None
    # How precise it is: 30 is a building or venue, 26 a street and 16 a city.
    place_rank: int
    category: str
    # What it's called in an address.
    addresstype: str
    lat: str
    lon: str
    display_name: str
    address: dict[str, str]


WRIGLEY_FIELD: Place = {
    "osm_type": "way",
    "osm_id": 24790111,
    "place_rank": 30,
    "category": "leisure",
    "addresstype": "leisure",
    "lat": "41.9481",
    "lon": "-87.6557",
    "display_name": (
        "Wrigley Field, 1060, West Addison Street, Chicago, Cook County, Illinois, 60613,"
        " United States"
    ),
    "address": {
        "house_number": "1060",
        "road": "West Addison Street",
        "city": "Chicago",
        "county": "Cook County",
        "state": "Illinois",
        "ISO3166-2-lvl4": "US-IL",
        "postcode": "60613",
        "country_code": "us",
    },
}

# Where the listed LANs in tests are held, unless told otherwise.
CONVENTION_CENTER_ADDRESS = "400 N High St, Columbus, OH"
CONVENTION_CENTER: Place = {
    "osm_type": "way",
    "osm_id": 34633854,
    "place_rank": 30,
    "category": "building",
    "addresstype": "building",
    "lat": "39.9702",
    "lon": "-83.0007",
    "display_name": (
        "Greater Columbus Convention Center, 400, North High Street, Columbus, Franklin County,"
        " Ohio, 43215, United States"
    ),
    "address": {
        "house_number": "400",
        "road": "North High Street",
        "city": "Columbus",
        "county": "Franklin County",
        "state": "Ohio",
        "ISO3166-2-lvl4": "US-OH",
        "postcode": "43215",
        "country_code": "us",
    },
}

COLUMBUS: Place = {
    "osm_type": "relation",
    "osm_id": 182706,
    "place_rank": 16,
    "category": "boundary",
    "addresstype": "city",
    "lat": "39.9623",
    "lon": "-83.0007",
    "display_name": "Columbus, Franklin County, Ohio, United States",
    "address": {
        "city": "Columbus",
        "county": "Franklin County",
        "state": "Ohio",
        "ISO3166-2-lvl4": "US-OH",
        "country_code": "us",
    },
}

# On the river across from Detroit, which is in another timezone.
WINDSOR_ARENA_ADDRESS = "8787 McHugh St, Windsor, ON"
WINDSOR_ARENA: Place = {
    "osm_type": "way",
    "osm_id": 41208843,
    "place_rank": 30,
    "category": "leisure",
    "addresstype": "leisure",
    "lat": "42.3178",
    "lon": "-82.9242",
    "display_name": "WFCU Centre, 8787, McHugh Street, Windsor, Ontario, N8S 0A1, Canada",
    "address": {
        "house_number": "8787",
        "road": "McHugh Street",
        "city": "Windsor",
        "state": "Ontario",
        "ISO3166-2-lvl4": "CA-ON",
        "postcode": "N8S 0A1",
        "country_code": "ca",
    },
}

# West Addison Street itself, with no house number.
STREET: Place = WRIGLEY_FIELD | {
    "place_rank": 26,
    "category": "highway",
    "addresstype": "road",
    "lat": "41.9471",
    "lon": "-87.6561",
    "display_name": "West Addison Street, Chicago, Cook County, Illinois, 60613, United States",
    "address": {
        key: value for key, value in WRIGLEY_FIELD["address"].items() if key != "house_number"
    },
}


class FakeNominatim:
    """
    Finds the convention center and the places a test has put on the map, each only by the exact
    text it's listed under. It remembers what it was asked, by whom and when.
    """

    def __init__(self) -> None:
        self.places: dict[str, list[Place]] = {CONVENTION_CENTER_ADDRESS: [CONVENTION_CENTER]}
        self.searches: list[str] = []
        self.search_times: list[float] = []
        self.user_agents: list[str] = []
        self.failing_status: int | None = None
        self.times_out = False
        self.during_searches: Callable[[], Awaitable[None]] | None = None

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if (request.method, request.path) != ("GET", "/search"):
            return None
        self.searches.append(request.query["q"])
        self.search_times.append(time.monotonic())
        self.user_agents.append(request.headers["user-agent"])
        if self.times_out:
            raise httpx.ReadTimeout("Nominatim took too long")
        if self.failing_status is not None:
            return OutsideResponse(self.failing_status, {"error": "Unavailable"})
        countries = (
            request.query["countrycodes"].split(",") if "countrycodes" in request.query else None
        )
        found = [
            place
            for place in self.places.get(request.query["q"], [])
            if countries is None or place["address"]["country_code"] in countries
        ]
        return OutsideResponse(
            200, list(found[: int(request.query.get("limit", "10"))]), self.during_searches
        )
