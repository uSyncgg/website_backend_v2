import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import text

from app.core.db import AsyncSessionLocal
from tests.support.accounts import create_account
from tests.support.address_search import next_lookup_in, search_address
from tests.support.fake_nominatim import WRIGLEY_FIELD, FakeNominatim
from tests.support.outside_services import OutsideServices
from tests.support.responses import assert_refused, json_object

# A host looking up a LAN's address and choosing between the matches.

ADDRESS = "1060 W Addison St, Chicago, IL"
SEARCH_IS_DOWN = "The address search is down right now. Please try again later."


async def test_a_host_finds_a_match_for_an_address(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]

    [match] = json_object(await search_address(client, host, ADDRESS))["matches"]

    assert match.pop("reference")
    assert match == {
        "address": WRIGLEY_FIELD["display_name"],
        "city": "Chicago",
        "state": "IL",
    }


async def test_a_place_outside_a_city_goes_by_its_town_or_county(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    in_a_town = {"town": "Galena", "county": "Jo Daviess County", "ISO3166-2-lvl4": "US-IL"}
    in_the_country = {"county": "Jo Daviess County", "ISO3166-2-lvl4": "US-IL"}
    fake_nominatim.places["Main Street"] = [
        WRIGLEY_FIELD | {"address": in_a_town | {"country_code": "us"}},
        WRIGLEY_FIELD | {"address": in_the_country | {"country_code": "us"}},
    ]

    matches = json_object(await search_address(client, host, "Main Street"))["matches"]

    assert [match["city"] for match in matches] == ["Galena", "Jo Daviess County"]


async def test_houses_on_one_street_have_different_references(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    """Nominatim gives house numbers it works out from a street that street's id."""

    host = await create_account("host")
    next_door = {**WRIGLEY_FIELD["address"], "house_number": "1062"}
    fake_nominatim.places[ADDRESS] = [
        WRIGLEY_FIELD,
        WRIGLEY_FIELD | {"address": next_door},
    ]

    matches = json_object(await search_address(client, host, ADDRESS))["matches"]

    assert len({match["reference"] for match in matches}) == 2


async def test_at_most_5_matches_and_only_from_the_united_states(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    in_canada = WRIGLEY_FIELD | {
        "address": {"city": "Toronto", "ISO3166-2-lvl4": "CA-ON", "country_code": "ca"}
    }
    in_chicago = [WRIGLEY_FIELD | {"osm_id": number} for number in range(1, 8)]
    fake_nominatim.places["Main Street"] = [in_canada, *in_chicago]

    matches = json_object(await search_address(client, host, "Main Street"))["matches"]

    assert [match["city"] for match in matches] == ["Chicago"] * 5


@pytest.mark.parametrize(
    "typed",
    [
        "1060 W Addison St, Suite 200, Chicago, IL",
        "1060 W Addison St Ste. B, Chicago, IL",
        "1060 W Addison St, Apt 3B, Chicago, IL",
        "1060 W Addison St #200, Chicago, IL",
        "1060 W Addison St, 3rd Floor, Chicago, IL",
        "Unit B-12, 1060 W Addison St, Chicago, IL",
    ],
)
async def test_an_address_not_found_with_its_unit_is_tried_without_it(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, typed: str
):
    host = await create_account("host")
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]

    [match] = json_object(await search_address(client, host, typed))["matches"]

    assert match["address"] == WRIGLEY_FIELD["display_name"]
    assert fake_nominatim.searches == [typed, ADDRESS]


@pytest.mark.parametrize(
    "typed", [ADDRESS, "12 Market St, Ste. Genevieve, MO", "100 Biscayne Blvd, Miami, FL 33132"]
)
async def test_an_address_with_no_unit_that_isnt_found_has_no_matches(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, typed: str
):
    host = await create_account("host")

    found = json_object(await search_address(client, host, typed))

    assert found == {"matches": []}
    assert fake_nominatim.searches == [typed]


@pytest.mark.parametrize("status", [403, 429, 500])
async def test_an_error_from_nominatim_means_the_search_is_down(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, status: int
):
    host = await create_account("host")
    fake_nominatim.failing_status = status

    assert_refused(await search_address(client, host, ADDRESS), 503, SEARCH_IS_DOWN)


async def test_nominatim_taking_too_long_means_the_search_is_down(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    fake_nominatim.times_out = True

    assert_refused(await search_address(client, host, ADDRESS), 503, SEARCH_IS_DOWN)


async def test_searches_at_the_same_time_reach_nominatim_a_second_apart(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    hosts = [await create_account("host") for _ in range(3)]
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]

    responses = await asyncio.gather(*(search_address(client, host, ADDRESS) for host in hosts))

    assert [response.status_code for response in responses] == [200] * 3
    first, second, third = fake_nominatim.search_times
    assert second - first >= 1
    assert third - second >= 1


async def test_a_search_waits_for_the_turns_other_servers_took(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]
    await next_lookup_in(timedelta(seconds=2))
    started = asyncio.get_running_loop().time()

    json_object(await search_address(client, host, ADDRESS))

    assert asyncio.get_running_loop().time() - started >= 1.9


async def test_a_search_that_would_wait_too_long_is_answered_as_down(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    await next_lookup_in(timedelta(minutes=1))

    assert_refused(await search_address(client, host, ADDRESS), 503, SEARCH_IS_DOWN)

    assert fake_nominatim.searches == []


async def test_no_transaction_stays_open_during_a_search(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]
    open_transactions: list[int] = []

    async def count_open_transactions() -> None:
        async with AsyncSessionLocal() as db:
            counted = await db.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND xact_start IS NOT NULL AND pid <> pg_backend_pid()"
                    " AND backend_type = 'client backend'"
                )
            )
            open_transactions.append(counted.scalar_one())

    fake_nominatim.during_searches = count_open_transactions

    json_object(await search_address(client, host, ADDRESS))

    assert open_transactions == [0]


async def test_searches_tell_nominatim_who_is_asking(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")

    await search_address(client, host, ADDRESS)

    [user_agent] = fake_nominatim.user_agents
    assert "uSync" in user_agent
    assert "contact@example.com" in user_agent


async def test_searches_can_move_to_another_nominatim_server(
    client: httpx.AsyncClient,
    outside_services: OutsideServices,
    monkeypatch: pytest.MonkeyPatch,
):
    host = await create_account("host")
    other_server = FakeNominatim()
    other_server.places[ADDRESS] = [WRIGLEY_FIELD]
    outside_services.allow("nominatim.example.com", other_server)
    monkeypatch.setenv("NOMINATIM_URL", "https://nominatim.example.com/")

    matches = json_object(await search_address(client, host, ADDRESS))["matches"]

    assert len(matches) == 1


async def test_searching_needs_a_login(client: httpx.AsyncClient):
    refused = await client.post("/addresses/search", json={"address": ADDRESS})

    assert_refused(refused, 401, "Not authenticated")


async def test_a_blank_address_is_refused(client: httpx.AsyncClient):
    host = await create_account("host")

    assert (await search_address(client, host, "   ")).status_code == 422


async def test_each_account_can_search_10_times_a_minute(client: httpx.AsyncClient):
    host, other_host = await create_account("host"), await create_account("host")
    # Answered at once, so 10 searches don't take 10 turns.
    await next_lookup_in(timedelta(minutes=1))

    statuses = [(await search_address(client, host, ADDRESS)).status_code for _ in range(11)]

    assert statuses == [503] * 10 + [429]
    assert (await search_address(client, other_host, ADDRESS)).status_code == 503
