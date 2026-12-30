from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.core import clock
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, create_staff
from tests.support.address_search import (
    NEITHER_PICKED_NOR_BY_HAND,
    SEARCH_IS_DOWN,
    change_address,
    count_transactions_during_searches,
    next_lookup_in,
    pick_address,
    reference_to,
)
from tests.support.completed_events import complete_event
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.event_drafts import (
    HOSTED_LAN,
    LAN_KINDS,
    LISTED_CONVENTION,
    LISTED_LAN,
    draft_of,
    public_pages_with,
    publish_draft,
    published,
    save,
    saved_form,
    start_draft,
    without_address,
)
from tests.support.event_images import remove_event_image
from tests.support.event_records import stored_event
from tests.support.fake_nominatim import (
    COLUMBUS,
    CONVENTION_CENTER,
    CONVENTION_CENTER_ADDRESS,
    STREET,
    WRIGLEY_FIELD,
    FakeNominatim,
)
from tests.support.hosted_events import (
    add_entries,
    add_event_admin,
    create_event,
    discover,
    entry_ids,
    event_page,
    hosted_events,
    posted,
    seed_and_publish,
)
from tests.support.information_pages import LAN_PAGE
from tests.support.listed_brackets import create_bracket
from tests.support.notifications import about_event
from tests.support.passes import add_tier, create_lan
from tests.support.responses import assert_refused, assert_refused_for, json_list, json_object
from tests.support.staff_listings import as_it_is
from tests.support.whole_events import cancel, lan_starting, start_in

# A host picking the match for their LAN's address on a Draft Event, publishing with its pin, and
# changing the address afterwards.

ADDRESS = "1060 W Addison St, Suite 200, Chicago, IL"
MATCH = {
    "address": WRIGLEY_FIELD["display_name"],
    "city": "Chicago",
    "state": "IL",
    "exact": True,
    "latitude": 41.9481,
    "longitude": -87.6557,
    "timezone": "America/Chicago",
}
# 11:30 PM on the 4th in Chicago, and already the 5th in Columbus.
LATE = "2030-01-05T05:30:00Z"
IN_CHICAGO: dict[str, Any] = {"address": ADDRESS, "startsAt": LATE, "endDate": "2030-01-04"}
# Just after midnight on the 5th in Columbus, and still the 4th in Chicago.
IN_COLUMBUS: dict[str, Any] = {"address": CONVENTION_CENTER_ADDRESS, "startsAt": LATE}


@pytest.fixture(autouse=True)
def wrigley_field(fake_nominatim: FakeNominatim) -> None:
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]


async def seen_address(
    client: httpx.AsyncClient, account: Account, event_id: object
) -> dict[str, Any]:
    return json_object(await client.get(f"/events/{event_id}/address", headers=account.headers))


# ---- on a Draft Event --------------------------------------------------------------------


async def test_picking_a_match_saves_it_on_the_draft(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, name="Friday Cup")
    reference = await reference_to(client, host, ADDRESS)

    picked = json_object(await pick_address(client, host, draft_id, f" {ADDRESS} ", reference))

    expected = {"name": "Friday Cup", "address": ADDRESS, "addressMatch": MATCH}
    assert picked["form"] == expected
    assert await saved_form(client, host, draft_id) == expected


@pytest.mark.parametrize("edited_first", [False, True], ids=["pick", "edit, then pick"])
@LAN_KINDS
async def test_a_drafts_start_keeps_its_local_time_when_a_match_in_another_timezone_is_picked(
    client: httpx.AsyncClient, form: dict[str, Any], edited_first: bool
):
    host = await create_account("host")
    draft_id = await draft_of(client, host, form | IN_COLUMBUS)
    if edited_first:
        # Which drops the old match, and its timezone with it.
        json_object(await save(client, host, draft_id, address=ADDRESS))
    reference = await reference_to(client, host, ADDRESS)

    picked = json_object(await pick_address(client, host, draft_id, ADDRESS, reference))["form"]

    assert datetime.fromisoformat(picked["startsAt"]) == datetime(2030, 1, 5, 6, 30, tzinfo=UTC)
    assert picked.get("endDate") == form.get("endDate")
    assert "timezone" not in picked


async def test_a_drafts_start_follows_a_pick_from_the_timezone_entered_by_hand(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, startsAt=LATE, timezone="America/Los_Angeles")
    reference = await reference_to(client, host, ADDRESS)

    picked = json_object(await pick_address(client, host, draft_id, ADDRESS, reference))["form"]

    # 9:30 PM.
    assert datetime.fromisoformat(picked["startsAt"]) == datetime(2030, 1, 5, 3, 30, tzinfo=UTC)


@pytest.mark.parametrize("timezone", [None, "America/Chicago"])
async def test_a_drafts_start_stays_if_its_timezone_wasnt_known_or_is_the_same(
    client: httpx.AsyncClient, timezone: str | None
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, startsAt=LATE, timezone=timezone)
    reference = await reference_to(client, host, ADDRESS)

    picked = json_object(await pick_address(client, host, draft_id, ADDRESS, reference))["form"]

    assert picked["startsAt"] == LATE


async def test_the_picked_house_is_saved_not_another_on_its_street(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    """Nominatim gives house numbers it works out from a street that street's id."""

    host = await create_account("host")
    fake_nominatim.places["W Addison St"] = [
        WRIGLEY_FIELD,
        WRIGLEY_FIELD
        | {
            "lat": "41.9482",
            "display_name": "1062, West Addison Street, Chicago",
            "address": {**WRIGLEY_FIELD["address"], "house_number": "1062"},
        },
    ]
    draft_id = await start_draft(client, host)
    reference = await reference_to(client, host, "W Addison St", number=1)

    json_object(await pick_address(client, host, draft_id, "W Addison St", reference))

    match = (await saved_form(client, host, draft_id))["addressMatch"]
    assert (match["address"], match["latitude"]) == ("1062, West Addison Street, Chicago", 41.9482)


@pytest.mark.parametrize(
    ("changes", "kept"),
    [
        ({"address": "1 Main St, Dayton, OH"}, False),
        ({"address": None}, False),
        ({"address": f" {ADDRESS} "}, True),
        ({"name": "Saturday Cup"}, True),
    ],
    ids=["another address", "no address", "the same address", "another field"],
)
async def test_only_changing_the_address_clears_its_match(
    client: httpx.AsyncClient, changes: dict[str, Any], kept: bool
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, address=ADDRESS)

    json_object(await save(client, host, draft_id, **changes))

    assert (await saved_form(client, host, draft_id)).get("addressMatch") == (
        MATCH if kept else None
    )


@pytest.mark.parametrize(
    "sent", [{"latitude": 1.5, "longitude": 1.5}, {"timezone": "Pacific/Honolulu"}]
)
async def test_coordinates_or_a_timezone_sent_with_a_pick_are_refused(
    client: httpx.AsyncClient, sent: dict[str, Any]
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    reference = await reference_to(client, host, ADDRESS)

    refused = await client.put(
        f"/event-drafts/{draft_id}/address",
        json={"address": ADDRESS, "reference": reference} | sent,
        headers=host.headers,
    )

    assert refused.status_code == 422
    assert await saved_form(client, host, draft_id) == {}


async def test_a_match_cant_be_saved_without_picking_it(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, address=ADDRESS)

    refused = await save(client, host, draft_id, addressMatch=MATCH | {"latitude": 1.5})

    assert refused.status_code == 422
    assert (await saved_form(client, host, draft_id))["addressMatch"] == MATCH


async def test_a_match_that_isnt_found_any_more_leaves_the_draft_as_it_was(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, address=CONVENTION_CENTER_ADDRESS)
    before = await saved_form(client, host, draft_id)
    reference = await reference_to(client, host, ADDRESS)
    fake_nominatim.places[ADDRESS] = [CONVENTION_CENTER]

    for picked in (reference, "made up"):
        assert_refused_for(
            await pick_address(client, host, draft_id, ADDRESS, picked),
            {"reference": "That address can't be found any more. Search for it again."},
        )

    assert await saved_form(client, host, draft_id) == before


async def test_a_pick_while_the_search_is_down_leaves_the_draft_as_it_was(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, address=CONVENTION_CENTER_ADDRESS)
    before = await saved_form(client, host, draft_id)
    reference = await reference_to(client, host, ADDRESS)
    fake_nominatim.failing_status = 500

    refused = await pick_address(client, host, draft_id, ADDRESS, reference)

    assert_refused(refused, 503, SEARCH_IS_DOWN)
    assert await saved_form(client, host, draft_id) == before


async def test_a_pick_for_someone_elses_draft_isnt_even_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host, other = await create_account("host"), await create_account("host")
    draft_id = await start_draft(client, host)
    reference = await reference_to(client, other, ADDRESS)
    searches = len(fake_nominatim.searches)

    refused = await pick_address(client, other, draft_id, ADDRESS, reference)

    assert_refused(refused, 404, "Draft event not found.")
    assert len(fake_nominatim.searches) == searches
    assert await saved_form(client, host, draft_id) == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"address": "1 Main St, Dayton, OH"},
        {"address": None},
        {"city": "Dayton"},
        {"state": None},
        {"timezone": "America/Chicago"},
    ],
    ids=["another address", "no address", "city", "no state", "timezone"],
)
async def test_a_pick_is_refused_if_what_was_entered_changed_during_the_lookup(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, changes: dict[str, Any]
):
    host = await create_account("host")
    entered = {"city": "Columbus", "state": "OH", "timezone": "America/New_York"}
    draft_id = await start_draft(client, host)
    json_object(await save(client, host, draft_id, address="1 High St", **entered))
    reference = await reference_to(client, host, ADDRESS)

    async def save_in_another_tab() -> None:
        json_object(await save(client, host, draft_id, **changes))

    fake_nominatim.during_searches = save_in_another_tab

    refused = await pick_address(client, host, draft_id, ADDRESS, reference)

    assert_refused(
        refused, 409, "The address changed while this match was being saved. Pick it again."
    )
    after = {"address": "1 High St"} | entered | changes
    assert await saved_form(client, host, draft_id) == {
        key: value for key, value in after.items() if value is not None
    }


async def test_a_pick_keeps_other_fields_saved_during_the_lookup(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    reference = await reference_to(client, host, ADDRESS)

    async def save_in_another_tab() -> None:
        json_object(await save(client, host, draft_id, name="Friday Cup"))

    fake_nominatim.during_searches = save_in_another_tab

    json_object(await pick_address(client, host, draft_id, ADDRESS, reference))

    assert await saved_form(client, host, draft_id) == {
        "name": "Friday Cup",
        "address": ADDRESS,
        "addressMatch": MATCH,
    }


async def test_no_transaction_stays_open_while_a_pick_is_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    reference = await reference_to(client, host, ADDRESS)
    open_transactions = count_transactions_during_searches(fake_nominatim)

    json_object(await pick_address(client, host, draft_id, ADDRESS, reference))

    assert open_transactions == [0]


async def test_each_account_can_pick_10_addresses_a_minute(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    reference = await reference_to(client, host, ADDRESS)

    picks = [await pick_address(client, host, draft_id, ADDRESS, reference) for _ in range(11)]

    assert [pick.status_code for pick in picks] == [200] * 10 + [429]


# ---- publishing --------------------------------------------------------------------------


@LAN_KINDS
async def test_a_lan_is_published_with_the_exact_pin_city_and_dates_of_its_address(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, form: dict[str, Any]
):
    host = await create_account("host")
    draft_id = await draft_of(client, host, form | IN_CHICAGO)
    searches = len(fake_nominatim.searches)
    # So a lookup would be answered as down.
    await next_lookup_in(timedelta(minutes=1))

    json_object(await publish_draft(client, host, draft_id))

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"]) == ("Chicago, IL", 41.9481, -87.6557)
    assert page["date"] == "January 4, 2030"
    assert len(fake_nominatim.searches) == searches


async def test_a_hosted_lans_page_has_the_timezone_of_its_address(client: httpx.AsyncClient):
    host = await create_account("host")
    await published(client, host, HOSTED_LAN | IN_CHICAGO)
    [lan] = await hosted_events(client, host)
    lan_without_address = await posted(client, host, eventType="lan", venue="The old arcade")

    assert (await event_page(client, lan["id"]))["timezone"] == "America/Chicago"
    assert (await event_page(client, lan_without_address))["timezone"] is None


async def test_a_hosted_lan_has_a_pin_but_isnt_among_the_listed_lans(client: httpx.AsyncClient):
    host = await create_account("host")
    await published(client, host, HOSTED_LAN | IN_CHICAGO)

    [event] = await hosted_events(client, host)
    [card] = await discover(client, "halo", "lan")
    for shown in (await event_page(client, event["id"]), card):
        assert (shown["venue"], shown["lat"], shown["long"]) == ("Chicago, IL", 41.9481, -87.6557)
    for listing in ("lans/Halo", "all_lans"):
        assert json_list(await client.get(f"/events/{listing}")) == []


async def test_the_last_day_is_checked_in_the_addresss_timezone(client: httpx.AsyncClient):
    host = await create_account("host")
    in_columbus = LISTED_LAN | IN_CHICAGO | {"address": CONVENTION_CENTER_ADDRESS}
    draft_id = await draft_of(client, host, in_columbus)
    # What the client says the timezone is makes no difference.
    json_object(await save(client, host, draft_id, timezone="America/Chicago"))

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(refused, {"endDate": "The event can't end before the day it starts."})


@LAN_KINDS
async def test_an_address_with_no_match_is_refused_with_the_drafts_other_problems(
    client: httpx.AsyncClient, form: dict[str, Any]
):
    host = await create_account("host")
    draft_id = await draft_of(client, host, without_address(form))
    by_hand = {"address": ADDRESS, "timezone": "America/Chicago"}
    await save(client, host, draft_id, name=" ", startsAt=LATE, **by_hand)

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused,
        {
            "name": "Give the event a name.",
            "address": NEITHER_PICKED_NOR_BY_HAND,
        },
    )


async def test_switching_between_listed_and_hosted_keeps_the_address_and_match(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    draft_id = await draft_of(client, host, LISTED_LAN | IN_CHICAGO)

    for form in (HOSTED_LAN, LISTED_LAN, HOSTED_LAN):
        changes = without_address(form) | {"startsAt": LATE}
        json_object(await save(client, host, draft_id, **changes))

    json_object(await publish_draft(client, host, draft_id))
    assert await seen_address(client, host, draft_id) == {
        "address": ADDRESS,
        "matchedAddress": MATCH["address"],
    }


# ---- who sees the address ----------------------------------------------------------------


@LAN_KINDS
async def test_only_a_signed_in_request_by_those_who_run_it_has_the_address(
    client: httpx.AsyncClient, form: dict[str, Any]
):
    host, stranger = await create_account("host"), await create_account()
    event_id = await published(client, host, form | IN_CHICAGO)

    for account in (host, await create_staff(can_manage_money=False)):
        assert await seen_address(client, account, event_id) == {
            "address": ADDRESS,
            "matchedAddress": MATCH["address"],
        }
    refused = await client.get(f"/events/{event_id}/address", headers=stranger.headers)
    assert_refused(refused, 404, "Event not found.")
    signed_out = await client.get(f"/events/{event_id}/address")
    assert_refused(signed_out, 401, "Not authenticated")

    # The street, as it was typed and as it was matched.
    assert await public_pages_with(client, host, "Addison") == []
    assert LAN_PAGE in await public_pages_with(client, host, "Chicago, IL")


async def test_a_lan_from_before_addresses_has_none(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner)

    assert await seen_address(client, owner, lan.event_id) == {
        "address": None,
        "matchedAddress": None,
    }


async def test_a_lan_keeps_its_address_and_pin_when_it_converts_to_hosted(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    event_id = await published(client, host, LISTED_LAN | IN_CHICAGO)
    address = await seen_address(client, host, event_id)
    settings = {"gameTitle": "halo_3", "teamSize": "4v4"}

    json_object(await convert(client, event_id, host, conversion_form(host, **settings)))

    page = json_object(await client.get(LAN_PAGE))
    assert (page["hosting"], page["lat"], page["long"]) == ("hosted", 41.9481, -87.6557)
    assert await seen_address(client, host, event_id) == address


# ---- changing a published LAN's address --------------------------------------------------


async def shown_place(client: httpx.AsyncClient) -> tuple[object, ...]:
    page = json_object(await client.get(LAN_PAGE))
    return page["location"], page["lat"], page["long"], page["date"]


async def start_of(client: httpx.AsyncClient, host: Account, event_id: object) -> datetime:
    for hosted in await hosted_events(client, host):
        return datetime.fromisoformat(hosted["startsAt"])
    return datetime.fromisoformat((await as_it_is(client, event_id))["startsAt"])


@pytest.mark.parametrize(
    ("form", "dates"),
    [
        (LISTED_LAN, "January 5 - 6, 2030"),
        (LISTED_CONVENTION, "January 5 - 6, 2030"),
        (HOSTED_LAN, "January 5, 2030"),
    ],
    ids=["listed LAN", "convention", "hosted LAN"],
)
async def test_a_new_address_moves_the_pin_city_and_timezone_and_keeps_the_local_start(
    client: httpx.AsyncClient, form: dict[str, Any], dates: str
):
    host = await create_account("host")
    event_id = await published(client, host, form | IN_COLUMBUS)
    assert await shown_place(client) == ("Columbus, OH", 39.9702, -83.0007, dates)
    reference = await reference_to(client, host, ADDRESS)

    changed = json_object(await change_address(client, host, event_id, f" {ADDRESS} ", reference))

    assert changed == {"address": ADDRESS, "matchedAddress": MATCH["address"]}
    assert await seen_address(client, host, event_id) == changed
    assert await shown_place(client) == ("Chicago, IL", 41.9481, -87.6557, dates)
    # Still half past midnight, now an hour later.
    assert await start_of(client, host, event_id) == datetime(2030, 1, 5, 6, 30, tzinfo=UTC)
    assert "Addison" not in (await client.get(LAN_PAGE)).text


@LAN_KINDS
async def test_a_lan_whose_start_would_have_passed_at_the_new_address_isnt_moved(
    client: httpx.AsyncClient, form: dict[str, Any]
):
    host = await create_account("host")
    event_id = await published(client, host, form | {"address": ADDRESS})
    await start_in(event_id, timedelta(minutes=30))
    before = await shown_place(client), await start_of(client, host, event_id)
    reference = await reference_to(client, host, CONVENTION_CENTER_ADDRESS)

    for account in (host, await create_staff()):
        refused = await change_address(
            client, account, event_id, CONVENTION_CENTER_ADDRESS, reference
        )
        assert_refused_for(
            refused,
            {"address": "In this address's timezone, the event's start has already passed."},
        )

    assert (await shown_place(client), await start_of(client, host, event_id)) == before


@LAN_KINDS
async def test_once_a_lan_has_started_its_owner_only_moves_it_within_its_timezone(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, form: dict[str, Any]
):
    fake_nominatim.places["Columbus"] = [COLUMBUS]
    host = await create_account("host")
    event_id = await published(client, host, form)
    await start_in(event_id, timedelta(minutes=-30))
    start = await start_of(client, host, event_id)
    elsewhere = await reference_to(client, host, ADDRESS)
    in_columbus = await reference_to(client, host, "Columbus")

    refused = await change_address(client, host, event_id, ADDRESS, elsewhere)
    assert refused.status_code == 409
    assert (await seen_address(client, host, event_id))["address"] == CONVENTION_CENTER_ADDRESS
    json_object(await change_address(client, host, event_id, "Columbus", in_columbus))

    assert (await seen_address(client, host, event_id))["address"] == "Columbus"
    assert await start_of(client, host, event_id) == start


@pytest.mark.parametrize("started", [timedelta(minutes=30), timedelta(days=1)])
async def test_staff_move_a_listed_lan_that_has_started_to_another_timezone(
    client: httpx.AsyncClient, started: timedelta
):
    host = await create_account("host")
    event_id = await published(client, host, LISTED_LAN)
    await start_in(event_id, -started)
    start = await start_of(client, host, event_id)
    staff = await create_staff()
    reference = await reference_to(client, staff, ADDRESS)

    json_object(await change_address(client, staff, event_id, ADDRESS, reference))

    assert await start_of(client, host, event_id) == start + timedelta(hours=1)


async def test_only_staff_move_a_hosted_lan_whose_start_has_passed_to_another_timezone(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    event_id = await published(client, host, HOSTED_LAN)
    await start_in(event_id, timedelta(minutes=-30))
    start = await start_of(client, host, event_id)
    reference = await reference_to(client, host, ADDRESS)

    refused = await change_address(client, host, event_id, ADDRESS, reference)
    assert_refused(
        refused,
        409,
        "This event's start has passed, so it can't move to another timezone. Delay it first.",
    )
    json_object(await change_address(client, await create_staff(), event_id, ADDRESS, reference))

    assert await start_of(client, host, event_id) == start + timedelta(hours=1)


async def test_only_staff_move_a_live_hosted_lan_to_another_timezone(client: httpx.AsyncClient):
    """Even where it would already have started: it's being played, so that's no surprise."""

    event = await create_event(event_type="lan", starts_at=clock.now() + timedelta(minutes=30))
    entries = await add_entries(event, 2)
    in_chicago = await reference_to(client, event.host, ADDRESS)
    json_object(await change_address(client, event.host, event.public_id, ADDRESS, in_chicago))
    await seed_and_publish(client, event, entry_ids(entries), event.host)
    start = await start_of(client, event.host, event.public_id)
    in_columbus = await reference_to(client, event.host, CONVENTION_CENTER_ADDRESS)
    move = (event.public_id, CONVENTION_CENTER_ADDRESS, in_columbus)

    assert_refused(
        await change_address(client, event.host, *move),
        409,
        "The bracket is live, so only uSync can move this event to another timezone. Contact uSync "
        "support.",
    )
    json_object(await change_address(client, await create_staff(), *move))

    moved_to = start - timedelta(hours=1)
    assert await start_of(client, event.host, event.public_id) == moved_to
    player = entries[0].team.captain
    everything = json_list(await client.get("/notifications", headers=player.headers))
    # Newest first.
    told = next(each["data"] for each in everything if each["type"] == "event_moved")
    assert (told["location"], datetime.fromisoformat(told["starts_at"])) == (
        "Columbus, OH",
        moved_to,
    )


async def moves_told_of(client: httpx.AsyncClient, account: Account) -> list[dict[str, Any]]:
    """What the account was told about the event moving, newest first."""

    told = json_list(await client.get("/notifications", headers=account.headers))
    assert {notification["type"] for notification in told} <= {"event_moved"}
    assert "Addison" not in str(told) and "High St" not in str(told)
    return [notification["data"] for notification in told]


async def test_everyone_entered_in_a_hosted_lan_is_told_where_it_moved_but_not_its_address(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    fake_nominatim.places["W Addison St"] = [STREET]
    # It has no timezone until it's given an address, so its start stays the same moment then.
    event = await create_event(event_type="lan", starts_at=datetime(2030, 1, 5, 0, tzinfo=UTC))
    entries = await add_entries(event, 2)
    about = about_event(event)
    in_columbus = about | {
        "location": "Columbus, OH",
        "starts_at": "2030-01-05T00:00:00+00:00",
        "timezone": "America/New_York",
    }
    in_chicago = about | {
        "location": "Chicago, IL",
        "starts_at": "2030-01-05T01:00:00+00:00",
        "timezone": "America/Chicago",
    }

    for address in (CONVENTION_CENTER_ADDRESS, ADDRESS, "W Addison St", "W Addison St"):
        reference = await reference_to(client, event.host, address)
        json_object(await change_address(client, event.host, event.public_id, address, reference))

    # Saving the address it already has isn't a move.
    for entry in entries:
        for player in entry.team.players:
            assert await moves_told_of(client, player) == [in_chicago, in_chicago, in_columbus]
    assert await moves_told_of(client, event.host) == []


async def test_a_new_venue_as_free_text_tells_everyone_entered_but_not_what_it_says(
    client: httpx.AsyncClient,
):
    """The text can be a full address, which only those who run the event may see."""

    event = await create_event(event_type="lan", starts_at=datetime(2030, 1, 5, 0, tzinfo=UTC))
    [entry] = await add_entries(event, 1)

    for changes in (
        {"venue": "New Arena, Chicago"},
        {"venue": "New Arena, Chicago", "description": "Bring a pad."},
    ):
        edited = await client.patch(
            f"/brackets/{event.public_id}", json=changes, headers=event.host.headers
        )
        assert json_object(edited)["venue"] == "New Arena, Chicago"

    # Once: the second edit doesn't move it.
    for player in entry.team.players:
        assert await moves_told_of(client, player) == [
            about_event(event)
            | {"location": None, "starts_at": "2030-01-05T00:00:00+00:00", "timezone": None}
        ]


async def test_an_online_events_venue_isnt_a_move(client: httpx.AsyncClient):
    event = await create_event()
    [entry] = await add_entries(event, 1)

    edited = await client.patch(
        f"/brackets/{event.public_id}", json={"venue": "Discord"}, headers=event.host.headers
    )

    json_object(edited)
    assert await moves_told_of(client, entry.team.captain) == []


async def test_a_refused_move_tells_nobody(client: httpx.AsyncClient):
    event = await create_event(event_type="lan")
    [entry] = await add_entries(event, 1)
    columbus = await reference_to(client, event.host, CONVENTION_CENTER_ADDRESS)
    json_object(
        await change_address(
            client, event.host, event.public_id, CONVENTION_CENTER_ADDRESS, columbus
        )
    )
    await start_in((await stored_event(event.public_id)).id, timedelta(minutes=-30))
    chicago = await reference_to(client, event.host, ADDRESS)

    refused = await change_address(client, event.host, event.public_id, ADDRESS, chicago)

    assert refused.status_code == 409
    assert len(await moves_told_of(client, entry.team.captain)) == 1


async def test_a_staff_built_bracket_starts_with_its_lan_after_a_move(client: httpx.AsyncClient):
    host, staff = await create_account("host"), await create_staff()
    lan = await create_lan(host=host)
    await add_tier(lan, requires_team=True, team_size=2)
    bracket_id = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    reference = await reference_to(client, host, ADDRESS)

    json_object(await change_address(client, host, bracket_id, ADDRESS, reference))

    # 1 PM in New York, then in Chicago.
    page = await event_page(client, bracket_id)
    assert datetime.fromisoformat(page["startsAt"]) == datetime(2030, 1, 1, 19, tzinfo=UTC)
    assert page["delays"] == []
    assert await start_of(client, host, lan.event_id) == datetime(2030, 1, 1, 19, tzinfo=UTC)


async def test_a_listed_lan_from_before_addresses_can_be_given_one(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner, path="/friday-cup", usync_pass=True)
    reference = await reference_to(client, owner, ADDRESS)

    changed = json_object(await change_address(client, owner, lan.event_id, ADDRESS, reference))

    assert changed == {"address": ADDRESS, "matchedAddress": MATCH["address"]}
    assert await shown_place(client) == ("Chicago, IL", 41.9481, -87.6557, "January 1, 2030")
    [listed] = json_list(await client.get("/events/lans/Halo"))
    assert listed["usync_pass"] is True


async def test_a_hosted_lan_with_a_venue_as_free_text_can_be_given_an_address(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    public_id = await posted(client, host, eventType="lan", venue="The old arcade")
    reference = await reference_to(client, host, ADDRESS)

    json_object(await change_address(client, host, public_id, ADDRESS, reference))

    page = await event_page(client, public_id)
    assert (page["venue"], page["lat"], page["long"]) == ("Chicago, IL", 41.9481, -87.6557)


async def test_an_event_admin_changes_a_hosted_lans_address(client: httpx.AsyncClient):
    event = await create_event(event_type="lan")
    admin = await add_event_admin(client, event)
    reference = await reference_to(client, admin, ADDRESS)

    changed = json_object(await change_address(client, admin, event.public_id, ADDRESS, reference))

    assert changed == {"address": ADDRESS, "matchedAddress": MATCH["address"]}
    page = await event_page(client, event)
    assert (page["venue"], page["lat"], page["long"]) == ("Chicago, IL", 41.9481, -87.6557)


async def test_a_new_address_shows_in_the_cached_listings_right_away(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner, verified=True)

    async def cached_location() -> str:
        [listed] = json_object(await client.get("/events/Halo/verified"))["lan_events"]
        location: str = listed["location"]
        return location

    assert await cached_location() == "Testville"
    reference = await reference_to(client, owner, ADDRESS)
    json_object(await change_address(client, owner, lan.event_id, ADDRESS, reference))
    assert await cached_location() == "Chicago, IL"


async def test_a_new_address_that_isnt_found_or_picked_changes_nothing(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    event_id = await published(client, host, LISTED_LAN | IN_COLUMBUS)
    before = await shown_place(client), await seen_address(client, host, event_id)
    reference = await reference_to(client, host, ADDRESS)

    for sent in (
        {"address": ADDRESS},
        {"address": ADDRESS, "city": "Chicago", "state": "IL", "timezone": "America/Chicago"},
        {"address": ADDRESS, "reference": reference, "latitude": 1.5, "longitude": 1.5},
    ):
        refused = await client.put(f"/events/{event_id}/address", json=sent, headers=host.headers)
        assert refused.status_code == 422
    fake_nominatim.failing_status = 500
    assert_refused(
        await change_address(client, host, event_id, ADDRESS, reference),
        503,
        SEARCH_IS_DOWN,
    )
    fake_nominatim.failing_status = None
    fake_nominatim.places[ADDRESS] = []
    assert_refused_for(
        await change_address(client, host, event_id, ADDRESS, reference),
        {"reference": "That address can't be found any more. Search for it again."},
    )

    assert (await shown_place(client), await seen_address(client, host, event_id)) == before


async def test_a_start_late_on_the_last_day_stays_on_it_in_a_timezone_further_east(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    event_id = await published(client, host, LISTED_LAN | IN_CHICAGO)
    reference = await reference_to(client, host, CONVENTION_CENTER_ADDRESS)

    json_object(await change_address(client, host, event_id, CONVENTION_CENTER_ADDRESS, reference))

    assert await shown_place(client) == ("Columbus, OH", 39.9702, -83.0007, "January 4, 2030")
    assert await start_of(client, host, event_id) == datetime(2030, 1, 5, 4, 30, tzinfo=UTC)


async def test_a_looked_up_address_cant_be_changed_as_free_text(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await published(client, host, HOSTED_LAN)
    [event] = await hosted_events(client, host)
    before = await shown_place(client), await seen_address(client, host, event_id)

    refused = await client.patch(
        f"/brackets/{event['id']}",
        json={"venue": "Toledo, OH", "name": "Saturday Cup"},
        headers=host.headers,
    )

    assert_refused(
        refused,
        409,
        "This LAN's place comes from its address. Search for the new address to change it.",
    )
    assert (await shown_place(client), await seen_address(client, host, event_id)) == before
    assert (await event_page(client, event["id"]))["name"] == "Friday Cup"


async def test_only_a_lan_or_convention_can_be_given_an_address(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    reference = await reference_to(client, host, ADDRESS)
    searches = len(fake_nominatim.searches)

    refused = await change_address(client, host, event_id, ADDRESS, reference)

    assert_refused(refused, 409, "Only a LAN or a convention has an address.")
    assert len(fake_nominatim.searches) == searches


type Refusing = Callable[[httpx.AsyncClient], Awaitable[tuple[Account, object]]]


async def _by_a_stranger(client: httpx.AsyncClient) -> tuple[Account, object]:
    lan = await create_lan(owner=await create_account("host"))
    return await create_account("host"), lan.event_id


async def _once_cancelled(client: httpx.AsyncClient) -> tuple[Account, object]:
    owner = await create_account("host")
    lan = await create_lan(owner=owner)
    json_object(await cancel(client, lan.event_id, owner))
    return owner, lan.event_id


async def _once_complete(client: httpx.AsyncClient) -> tuple[Account, object]:
    owner = await create_account("host")
    return owner, (await lan_starting(timedelta(days=-3), owner=owner)).event_id


async def _once_hosted_and_cancelled(client: httpx.AsyncClient) -> tuple[Account, object]:
    event = await create_event(event_type="lan")
    json_object(await cancel(client, event.public_id, event.host))
    return event.host, event.public_id


async def _once_hosted_and_paid_out(client: httpx.AsyncClient) -> tuple[Account, object]:
    event = await create_event(event_type="lan", entry_fee_cents=500)
    await complete_event(event, await add_entries(event, 2))
    await sweep_once()
    assert (await event_page(client, event))["stage"] == "paid_out"
    return event.host, event.public_id


@pytest.mark.parametrize(
    ("setting", "status_code"),
    [
        (_by_a_stranger, 404),
        (_once_cancelled, 409),
        (_once_complete, 409),
        (_once_hosted_and_cancelled, 409),
        (_once_hosted_and_paid_out, 409),
    ],
)
async def test_an_address_change_is_refused_like_an_image_change_and_isnt_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, setting: Refusing, status_code: int
):
    account, event_id = await setting(client)
    reference = await reference_to(client, account, ADDRESS)
    searches = len(fake_nominatim.searches)

    refused = await change_address(client, account, event_id, ADDRESS, reference)

    image_refused = await remove_event_image(client, account, event_id, "banner")
    assert refused.status_code == status_code
    assert (refused.status_code, refused.json()) == (
        image_refused.status_code,
        image_refused.json(),
    )
    assert len(fake_nominatim.searches) == searches


async def test_no_transaction_stays_open_while_a_new_address_is_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    owner = await create_account("host")
    lan = await create_lan(owner=owner)
    reference = await reference_to(client, owner, ADDRESS)
    open_transactions = count_transactions_during_searches(fake_nominatim)

    json_object(await change_address(client, owner, lan.event_id, ADDRESS, reference))

    assert open_transactions == [0]


async def test_a_lan_cancelled_while_its_new_address_is_looked_up_keeps_the_old_one(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    event_id = await published(client, host, LISTED_LAN | IN_COLUMBUS)
    before = await shown_place(client), await seen_address(client, host, event_id)
    reference = await reference_to(client, host, ADDRESS)

    async def cancel_it() -> None:
        json_object(await cancel(client, event_id, host))

    fake_nominatim.during_searches = cancel_it

    refused = await change_address(client, host, event_id, ADDRESS, reference)

    assert_refused(refused, 409, "This event was cancelled.")
    assert (await shown_place(client), await seen_address(client, host, event_id)) == before


async def test_each_account_can_change_an_address_10_times_a_minute(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner)
    reference = await reference_to(client, owner, ADDRESS)

    changes = [
        await change_address(client, owner, lan.event_id, ADDRESS, reference) for _ in range(11)
    ]

    assert [change.status_code for change in changes] == [200] * 10 + [429]
