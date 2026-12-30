import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.services.city_pins import look_up_waiting_city
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, create_staff, set_verified
from tests.support.address_search import (
    NEITHER_PICKED_NOR_BY_HAND,
    change_address,
    count_transactions_during_searches,
    let_time_pass_since_lookups,
    next_lookup_in,
    reference_to,
)
from tests.support.completed_events import complete_event
from tests.support.event_drafts import (
    HOSTED_LAN,
    LAN_KINDS,
    LISTED_LAN,
    age_draft,
    draft_ids,
    draft_of,
    pick_first_match,
    public_pages_with,
    publish,
    publish_draft,
    published,
    save,
    saved_form,
    start_draft,
    without_address,
)
from tests.support.event_records import stored_bracket
from tests.support.event_stages import ListedStage, reach_listed
from tests.support.fake_nominatim import (
    COLUMBUS,
    CONVENTION_CENTER_ADDRESS,
    STREET,
    WINDSOR_ARENA,
    WRIGLEY_FIELD,
    FakeNominatim,
    Place,
)
from tests.support.hosted_events import (
    ENTRY_FUNDED,
    HostedEvent,
    discover,
    event_page,
    hosted_events,
)
from tests.support.information_pages import LAN_PAGE
from tests.support.listing_caches import listing_caches
from tests.support.passes import Lan, create_lan
from tests.support.responses import assert_refused_for, json_list, json_object
from tests.support.staff_listings import STAFF_LAN, post_listing
from tests.support.whole_events import cancel

# LANs whose pin isn't on their building: the host picked a vaguer match, or none could be found and
# they entered the city by hand, which the sweeper then looks up.

TYPED = "The old mill, Mill Rd, Columbus, OH"
BY_HAND = {"address": TYPED, "city": "Columbus", "state": "OH", "timezone": "America/New_York"}
IN_COLUMBUS = (39.9623, -83.0007)
NO_PIN = (0.0, 0.0)


@pytest.fixture(autouse=True)
def columbus(fake_nominatim: FakeNominatim) -> None:
    fake_nominatim.places["Columbus, OH"] = [COLUMBUS]


async def draft_by_hand(
    client: httpx.AsyncClient, host: Account, form: dict[str, Any], **changes: Any
) -> str:
    """A complete LAN draft with no match picked. Changes set to None are left out."""

    draft_id = await draft_of(client, host, without_address(form))
    json_object(await save(client, host, draft_id, **BY_HAND | changes))
    return draft_id


async def published_by_hand(
    client: httpx.AsyncClient, form: dict[str, Any] = LISTED_LAN, **changes: Any
) -> Lan:
    """A LAN waiting for the sweeper to look its city up."""

    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, form, **changes)
    event = await publish(client, host, draft_id)
    return Lan(event_id=uuid.UUID(event["id"]), slug=event["path"].removeprefix("/"))


async def sweep_after(wait: timedelta) -> None:
    """The next run of the sweeper that looks cities up, that much later."""

    await let_time_pass_since_lookups(wait)
    await look_up_waiting_city(listing_caches())


async def next_sweep() -> None:
    await sweep_after(timedelta(minutes=1))


async def shown_pin(client: httpx.AsyncClient, page_url: str = LAN_PAGE) -> tuple[float, float]:
    page = json_object(await client.get(page_url))
    return page["lat"], page["long"]


# ---- publishing by hand ------------------------------------------------------------------


@LAN_KINDS
async def test_a_lan_is_published_by_hand_and_gets_its_citys_pin_from_the_next_sweep(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, form: dict[str, Any]
):
    await published_by_hand(client, form)

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"]) == ("Columbus, OH", *NO_PIN)
    assert page["pin_is_approximate"] is False
    assert fake_nominatim.searches == []

    await next_sweep()

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"]) == ("Columbus, OH", *IN_COLUMBUS)
    assert page["pin_is_approximate"] is True
    assert fake_nominatim.searches == ["Columbus, OH"]


async def test_a_hosted_lans_page_and_card_say_its_pin_is_approximate(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, HOSTED_LAN)
    await publish(client, host, draft_id)

    async def shown() -> list[tuple[float | None, float | None, bool]]:
        [event] = await hosted_events(client, host)
        [card] = await discover(client, "halo", "lan")
        page = await event_page(client, event["id"])
        return [(each["lat"], each["long"], each["pinIsApproximate"]) for each in (page, card)]

    assert await shown() == [(None, None, False)] * 2
    await next_sweep()
    assert await shown() == [(*IN_COLUMBUS, True)] * 2


async def test_dates_go_by_the_timezone_entered_by_hand(client: httpx.AsyncClient):
    # 7 PM on the 4th in Honolulu, and already the 5th in Columbus.
    await published_by_hand(
        client,
        city="Honolulu",
        state="hi",
        timezone="Pacific/Honolulu",
        startsAt="2030-01-05T05:00:00Z",
        endDate="2030-01-04",
    )

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["date"]) == ("Honolulu, HI", "January 4, 2030")


@LAN_KINDS
@pytest.mark.parametrize(
    ("left_out", "problems"),
    [
        (["city", "state", "timezone"], {"address": NEITHER_PICKED_NOR_BY_HAND}),
        (["city"], {"city": "Add the city."}),
        (["state", "timezone"], {"state": "Pick the state.", "timezone": "Pick the timezone."}),
        (
            ["address", "timezone"],
            {"address": "Add where the event is held.", "timezone": "Pick the timezone."},
        ),
    ],
    ids=["all of it", "city", "state and timezone", "address and timezone"],
)
async def test_what_is_missing_without_a_match_is_reported(
    client: httpx.AsyncClient,
    form: dict[str, Any],
    left_out: list[str],
    problems: dict[str, str],
):
    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, form, **dict.fromkeys(left_out))

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(refused, problems)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "Ohio"),
        ("state", "ZZ"),
        # Pages show the city, so no street belongs in it.
        ("city", "12 Mill Rd"),
        ("city", "Mill Rd, Columbus"),
        ("city", "x" * 101),
    ],
)
async def test_a_city_or_state_that_cant_be_one_isnt_saved(
    client: httpx.AsyncClient, field: str, value: str
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    assert (await save(client, host, draft_id, **{field: value})).status_code == 422


async def test_picking_a_match_later_replaces_what_was_entered_by_hand(client: httpx.AsyncClient):
    host = await create_account("host")
    honolulu = {"city": "Honolulu", "state": "HI", "timezone": "Pacific/Honolulu"}
    draft_id = await draft_by_hand(client, host, LISTED_LAN, **honolulu)

    await pick_first_match(client, host, draft_id, CONVENTION_CENTER_ADDRESS)

    assert honolulu.keys().isdisjoint(await saved_form(client, host, draft_id))
    await publish(client, host, draft_id)
    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"]) == ("Columbus, OH", 39.9702, -83.0007)
    assert page["pin_is_approximate"] is False


@LAN_KINDS
async def test_the_address_of_a_lan_published_by_hand_isnt_public(
    client: httpx.AsyncClient, form: dict[str, Any]
):
    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, form)
    await publish(client, host, draft_id)
    await next_sweep()

    seen = await client.get(f"/events/{draft_id}/address", headers=host.headers)
    assert json_object(seen) == {"address": TYPED, "matchedAddress": None}
    assert await public_pages_with(client, host, "old mill", "Mill Rd") == []
    assert LAN_PAGE in await public_pages_with(client, host, "Columbus, OH")


# ---- vague matches -----------------------------------------------------------------------

CHICAGO: Place = STREET | {
    "place_rank": 16,
    "category": "boundary",
    "addresstype": "city",
    "display_name": "Chicago",
}
POSTCODE: Place = STREET | {
    "osm_type": None,
    "osm_id": None,
    "place_rank": 21,
    "category": "place",
    "addresstype": "postcode",
    "display_name": "60613, Chicago, Cook County, Illinois, United States",
}
BUS_STOP: Place = STREET | {"place_rank": 30}
# A house number Nominatim worked out from its street, whose id and kind it gives.
HOUSE_ON_STREET: Place = STREET | {"address": WRIGLEY_FIELD["address"]}
VENUE: Place = STREET | {"place_rank": 30, "category": "leisure"}


@LAN_KINDS
@pytest.mark.parametrize(
    ("match", "approximate"),
    [
        (STREET, True),
        (CHICAGO, True),
        (POSTCODE, True),
        (BUS_STOP, True),
        (HOUSE_ON_STREET, False),
        (VENUE, False),
    ],
    ids=["street", "city", "postcode", "bus stop", "house on a street", "venue"],
)
async def test_only_a_match_on_a_building_or_venue_is_exact(
    client: httpx.AsyncClient,
    fake_nominatim: FakeNominatim,
    form: dict[str, Any],
    match: Place,
    approximate: bool,
):
    host = await create_account("host")
    fake_nominatim.places["W Addison St"] = [match]
    draft_id = await published(client, host, form | {"address": "W Addison St"})
    searches = len(fake_nominatim.searches)

    await next_sweep()

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"]) == ("Chicago, IL", 41.9471, -87.6561)
    assert page["pin_is_approximate"] is approximate
    seen = await client.get(f"/events/{draft_id}/address", headers=host.headers)
    assert json_object(seen) == {
        "address": "W Addison St",
        "matchedAddress": match["display_name"],
    }
    # It has a pin, so the sweeper leaves it alone.
    assert len(fake_nominatim.searches) == searches


# ---- the sweeper -------------------------------------------------------------------------


async def test_a_city_found_only_in_another_state_is_unknown_and_not_looked_up_again(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    in_georgia = COLUMBUS | {"address": COLUMBUS["address"] | {"ISO3166-2-lvl4": "US-GA"}}
    fake_nominatim.places["Columbus, OH"] = [in_georgia]
    await published_by_hand(client)

    await next_sweep()
    await next_sweep()

    assert await shown_pin(client) == NO_PIN
    assert fake_nominatim.searches == ["Columbus, OH"]


async def test_the_city_in_the_right_state_is_taken_among_others(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    in_georgia = COLUMBUS | {
        "lat": "32.4610",
        "address": COLUMBUS["address"] | {"ISO3166-2-lvl4": "US-GA"},
    }
    fake_nominatim.places["Columbus, OH"] = [in_georgia, COLUMBUS]
    await published_by_hand(client)

    await next_sweep()

    assert await shown_pin(client) == IN_COLUMBUS


WINDSOR: Place = WINDSOR_ARENA | {
    "place_rank": 16,
    "category": "boundary",
    "addresstype": "city",
    "lat": "42.3171",
    "lon": "-83.0353",
    "display_name": "Windsor, Ontario, Canada",
    "address": {"city": "Windsor", "ISO3166-2-lvl4": "CA-ON", "country_code": "ca"},
}


async def test_a_city_staff_entered_in_canada_gets_its_pin_there(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    in_connecticut = COLUMBUS | {
        "address": {"town": "Windsor", "ISO3166-2-lvl4": "US-CT", "country_code": "us"}
    }
    # As many as one search returns.
    fake_nominatim.places["Windsor, Ontario"] = [in_connecticut] * 5 + [WINDSOR]
    by_hand = {"city": "Windsor", "state": "on", "timezone": "America/Toronto"}
    json_object(await post_listing(client, await create_staff(), STAFF_LAN | by_hand), 201)
    assert json_object(await client.get(LAN_PAGE))["location"] == "Windsor, ON"

    await next_sweep()

    page = json_object(await client.get(LAN_PAGE))
    assert (page["lat"], page["long"], page["pin_is_approximate"]) == (42.3171, -83.0353, True)


async def test_a_city_in_california_isnt_looked_up_in_canada(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    ontario = COLUMBUS | {
        "lat": "34.0659",
        "lon": "-117.6485",
        "address": {"city": "Ontario", "ISO3166-2-lvl4": "US-CA", "country_code": "us"},
    }
    fake_nominatim.places["Ontario, CA"] = [WINDSOR] * 5 + [ontario]
    await published_by_hand(client, city="Ontario", state="CA", timezone="America/Los_Angeles")

    await next_sweep()

    assert await shown_pin(client) == (34.0659, -117.6485)


def kind_of_place(kind: str, name: str, latitude: str) -> Place:
    """A place in Ohio that isn't in any other city or town."""

    in_ohio = {key: value for key, value in COLUMBUS["address"].items() if key != "city"}
    return COLUMBUS | {"addresstype": kind, "lat": latitude, "address": in_ohio | {kind: name}}


COUNTY = kind_of_place("county", "Columbus", "39.1")
NEIGHBOURHOOD = kind_of_place("neighbourhood", "Columbus", "39.2")


@pytest.mark.parametrize("kind", ["city", "town", "village"])
async def test_the_pin_goes_on_the_city_not_a_county_or_neighbourhood_ranked_ahead_of_it(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, kind: str
):
    fake_nominatim.places["Columbus, OH"] = [
        COUNTY,
        NEIGHBOURHOOD,
        kind_of_place(kind, "Columbus", "39.9623"),
    ]
    await published_by_hand(client)

    await next_sweep()

    assert await shown_pin(client) == IN_COLUMBUS


async def test_a_city_found_only_as_a_county_or_neighbourhood_gets_no_pin(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    fake_nominatim.places["Columbus, OH"] = [COUNTY, NEIGHBOURHOOD]
    await published_by_hand(client)

    await next_sweep()

    assert await shown_pin(client) == NO_PIN


async def test_the_city_with_the_name_entered_wins_over_one_ranked_ahead_of_it(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    columbus_grove = kind_of_place("village", "Columbus Grove", "40.9195")
    fake_nominatim.places["columbus, OH"] = [columbus_grove, COLUMBUS]
    await published_by_hand(client, city="columbus")

    await next_sweep()

    assert await shown_pin(client) == IN_COLUMBUS


async def test_a_city_the_map_spells_differently_is_still_found(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    fake_nominatim.places["St. Paris, OH"] = [kind_of_place("village", "Saint Paris", "40.1284")]
    await published_by_hand(client, city="St. Paris")

    await next_sweep()

    assert await shown_pin(client) == (40.1284, -83.0007)


async def test_a_new_pin_shows_in_the_cached_listings_right_away(client: httpx.AsyncClient):
    host = await create_account("host")
    await set_verified(host)
    await publish(client, host, await draft_by_hand(client, host, LISTED_LAN))

    async def cached_pin() -> tuple[float, float]:
        [listed] = json_object(await client.get("/events/Halo/verified"))["lan_events"]
        return listed["lat"], listed["long"]

    assert await cached_pin() == NO_PIN
    await next_sweep()
    assert await cached_pin() == IN_COLUMBUS


async def test_the_sweeper_waits_longer_between_tries_while_nominatim_is_down(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    await published_by_hand(client)
    fake_nominatim.failing_status = 500

    async def tries_after(minutes: int) -> int:
        before = len(fake_nominatim.searches)
        await sweep_after(timedelta(minutes=minutes))
        return len(fake_nominatim.searches) - before

    # 1, 2, then 4 minutes apart.
    assert [await tries_after(1) for _ in range(8)] == [1, 1, 0, 1, 0, 0, 0, 1]
    # Never more than an hour, however long it's been down.
    assert [await tries_after(60) for _ in range(5)] == [1] * 5

    fake_nominatim.failing_status = None
    await sweep_after(timedelta(minutes=60))
    assert await shown_pin(client) == IN_COLUMBUS


async def test_waits_start_short_again_once_nominatim_has_answered(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    await published_by_hand(client)
    fake_nominatim.failing_status = 500
    for _ in range(4):
        await sweep_after(timedelta(hours=1))
    fake_nominatim.failing_status = None
    await sweep_after(timedelta(hours=1))
    second = await published_by_hand(client)
    fake_nominatim.failing_status = 500
    await next_sweep()
    fake_nominatim.failing_status = None

    await next_sweep()

    assert await shown_pin(client, f"/events/lans/{second.slug}/information") == IN_COLUMBUS


async def test_every_server_together_looks_up_one_city_each_15_seconds(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    """Nominatim's policy allows a regular script 4 requests a minute."""

    for _ in range(3):
        await published_by_hand(client)
    await let_time_pass_since_lookups(timedelta(minutes=1))

    await asyncio.gather(*(look_up_waiting_city(listing_caches()) for _ in range(3)))
    await sweep_after(timedelta(seconds=8))
    assert len(fake_nominatim.searches) == 1

    await sweep_after(timedelta(seconds=8))
    assert len(fake_nominatim.searches) == 2


async def test_a_city_isnt_looked_up_while_hosts_have_taken_every_turn(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    await published_by_hand(client)
    await next_lookup_in(timedelta(minutes=1))

    await look_up_waiting_city(listing_caches())

    assert fake_nominatim.searches == []
    assert await shown_pin(client) == NO_PIN


@pytest.mark.parametrize("stage", ["complete", "cancelled"])
async def test_a_listed_lan_that_is_over_isnt_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, stage: ListedStage
):
    await reach_listed(client, await published_by_hand(client), stage)

    await next_sweep()

    assert fake_nominatim.searches == []


async def test_a_hosted_lan_with_every_match_decided_isnt_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    """Even while its prizes wait to be paid."""

    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, HOSTED_LAN | ENTRY_FUNDED)
    await publish(client, host, draft_id)
    [event] = await hosted_events(client, host)
    bracket = await stored_bracket(event["id"])
    hosted = HostedEvent(
        id=uuid.UUID(bracket["id"]),
        public_id=event["id"],
        name=event["name"],
        host=host,
        team_size=4,
        entry_fee_cents=500,
    )
    await complete_event(hosted, [])
    assert (await event_page(client, event["id"]))["stage"] == "complete"

    await next_sweep()

    assert fake_nominatim.searches == []


async def test_a_lan_from_before_addresses_is_never_looked_up_or_marked(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    await create_lan(path="/friday-cup", lat=39.5, long=-83.5)
    await create_lan(path="/without-pin")

    await next_sweep()

    assert fake_nominatim.searches == []
    for lan in json_list(await client.get("/events/all_lans")):
        assert lan["pin_is_approximate"] is False


async def test_a_lookup_that_ends_after_its_lan_was_cancelled_changes_nothing(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    lan = await published_by_hand(client)

    async def cancel_it() -> None:
        await reach_listed(client, lan, "cancelled")

    fake_nominatim.during_searches = cancel_it

    await next_sweep()

    assert fake_nominatim.searches == ["Columbus, OH"]
    assert await shown_pin(client) == NO_PIN


async def test_a_lookup_that_ends_after_its_lan_got_another_address_changes_nothing(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, LISTED_LAN)
    await publish(client, host, draft_id)
    fake_nominatim.places["W Addison St"] = [STREET]
    reference = await reference_to(client, host, "W Addison St")
    searches = len(fake_nominatim.searches)

    async def move() -> None:
        # Or looking the new address up would do this again.
        fake_nominatim.during_searches = None
        moved = await change_address(client, host, draft_id, "W Addison St", reference)
        json_object(moved)

    fake_nominatim.during_searches = move

    await next_sweep()

    assert fake_nominatim.searches[searches:] == ["Columbus, OH", "W Addison St"]
    assert await shown_pin(client) == (41.9471, -87.6561)


async def test_a_lookup_that_ends_after_its_lan_was_deleted_changes_nothing(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, LISTED_LAN)
    await publish(client, host, draft_id)

    async def delete() -> None:
        json_object(await cancel(client, draft_id, host))
        deleted = await client.delete(f"/events/{draft_id}", headers=host.headers)
        assert deleted.status_code == 204, deleted.text

    fake_nominatim.during_searches = delete

    await next_sweep()

    assert fake_nominatim.searches == ["Columbus, OH"]
    assert (await client.get(LAN_PAGE)).status_code == 404


async def test_no_transaction_stays_open_while_a_city_is_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    await published_by_hand(client)
    open_transactions = count_transactions_during_searches(fake_nominatim)

    await next_sweep()

    assert open_transactions == [0]


async def test_a_slow_city_lookup_doesnt_hold_up_the_sweepers_other_work(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    await published_by_hand(client)
    host = await create_account("host")
    await age_draft(await start_draft(client, host), days=31)
    drafts_left: list[list[str]] = []

    async def sweep_the_rest() -> None:
        await sweep_once()
        drafts_left.append(await draft_ids(client, host))

    fake_nominatim.during_searches = sweep_the_rest

    await next_sweep()

    assert drafts_left == [[]]


# ---- changing the address ----------------------------------------------------------------


@pytest.mark.parametrize("pin", ["waiting", "city", "city not found"])
@pytest.mark.parametrize(
    ("match", "approximate"),
    [(WRIGLEY_FIELD, False), (STREET, True), (CHICAGO, True)],
    ids=["building", "street", "city"],
)
async def test_a_new_address_replaces_a_city_entered_by_hand(
    client: httpx.AsyncClient,
    fake_nominatim: FakeNominatim,
    pin: str,
    match: Place,
    approximate: bool,
):
    host = await create_account("host")
    draft_id = await draft_by_hand(client, host, LISTED_LAN)
    await publish(client, host, draft_id)
    if pin == "city not found":
        fake_nominatim.places["Columbus, OH"] = []
    if pin != "waiting":
        await next_sweep()
    assert await shown_pin(client) == (IN_COLUMBUS if pin == "city" else NO_PIN)
    fake_nominatim.places["Addison"] = [match]
    reference = await reference_to(client, host, "Addison")

    changed = await change_address(client, host, draft_id, "Addison", reference)

    assert json_object(changed) == {"address": "Addison", "matchedAddress": match["display_name"]}
    searches = len(fake_nominatim.searches)
    await next_sweep()
    assert len(fake_nominatim.searches) == searches
    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"]) == (
        "Chicago, IL",
        float(match["lat"]),
        float(match["lon"]),
    )
    assert page["pin_is_approximate"] is approximate


async def test_an_exact_pin_becomes_approximate_when_the_new_address_is_only_a_street(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await published(client, host, LISTED_LAN)
    fake_nominatim.places["W Addison St"] = [STREET]
    reference = await reference_to(client, host, "W Addison St")

    json_object(await change_address(client, host, draft_id, "W Addison St", reference))

    page = json_object(await client.get(LAN_PAGE))
    assert (page["lat"], page["long"], page["pin_is_approximate"]) == (41.9471, -87.6561, True)
