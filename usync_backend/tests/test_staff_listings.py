import asyncio
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core import clock
from app.services import event_limit
from tests.support.accounts import create_account, create_staff
from tests.support.address_search import (
    NEITHER_PICKED_NOR_BY_HAND,
    SEARCH_IS_DOWN,
    change_address,
    count_transactions_during_searches,
    pick_address,
    reference_to,
    search_address_as_staff,
)
from tests.support.audit_log import staff_actions_logged
from tests.support.event_drafts import HOSTED_LAN, LISTED_LAN, draft_of, published, save
from tests.support.event_images import (
    DEFAULT_BANNER,
    IMAGES,
    LAN_HEADER,
    OTHER_HEADER,
    remove_event_image,
    uploaded_to_event,
)
from tests.support.fake_nominatim import (
    CONVENTION_CENTER_ADDRESS,
    WINDSOR_ARENA,
    WINDSOR_ARENA_ADDRESS,
    FakeNominatim,
    Place,
)
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import posted as posted_hosted
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listings import UNCLAIMED
from tests.support.passes import create_lan
from tests.support.responses import assert_refused, assert_refused_for, json_list, json_object
from tests.support.staff_listings import (
    BY_HAND,
    STAFF_CONVENTION,
    STAFF_LAN,
    STAFF_TOURNAMENT,
    post_listing,
    posted_listing,
)
from tests.support.tournaments import ONLY_CALL_OF_DUTY
from tests.support.whole_events import DAY, HONOLULU, KIRITIMATI, lan_starting, staff_cancel

# uSync staff posting a listed event, which is live right away. It has no owner and no host
# profile. Who else may is in the event permission table.


async def test_a_lan_staff_post_is_listed_right_away(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    # So the listings are cached without the LAN.
    assert "friday-cup" not in (await client.get("/sitemap.xml")).text
    assert json_object(await client.get("/events/Halo/verified"))["lan_events"] == []

    posted = await posted_listing(
        client,
        staff,
        STAFF_LAN
        | {
            "details": ["Double elimination", "Bring your own controller."],
            "feeDetails": ["Venue Fee: $55", "Spectator Pass: $35"],
            "entryFeeCents": None,
            "verified": True,
        },
    )

    assert posted == {"id": posted["id"], "hosting": "listed", "path": "/friday-cup"}
    [listed] = json_list(await client.get("/events/lans/Halo"))
    assert listed == {
        "event_id": posted["id"],
        "name": "Friday Cup",
        "date": "January 4 - 6, 2030",
        "location": "Columbus, OH",
        "details": ["Double elimination", "Bring your own controller."],
        "fee_details": ["Venue Fee: $55", "Spectator Pass: $35"],
        "url": "https://example.gg/friday-cup",
        "header_img": LAN_HEADER,
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": True,
        "stage": "upcoming",
        "archived": False,
        "path": "/friday-cup",
        "lat": 39.9702,
        "long": -83.0007,
        "pin_is_approximate": False,
        "game": "Halo",
        "seo_title": "Friday Cup - Halo",
        "seo_description": "4v4 Halo LAN in Columbus, OH, January 4 - 6, 2030."
        " Double elimination. Bring your own controller.",
        "usync_pass": False,
    }
    page = json_object(await client.get(LAN_PAGE))
    assert page == listed | UNCLAIMED | {
        "hosting": "listed",
        "bracket_public_id": None,
        "passes_on_sale": False,
        "team_size": "4v4",
        "staff_fee_details": ["Venue Fee: $55", "Spectator Pass: $35"],
        "entry_fee_cents": None,
        "entry_fee_text": None,
        "prize_cents": None,
        "prize_basis": None,
        "prize_text": None,
    }
    assert "/lans/friday-cup" in (await client.get("/sitemap.xml")).text
    assert json_object(await client.get("/events/Halo/verified"))["lan_events"] == [listed]


async def test_a_listing_staff_post_can_be_claimed(client: httpx.AsyncClient):
    posted = await posted_listing(client, await create_staff(), STAFF_LAN)
    host = await create_account("host")

    claiming = await client.get(f"/host/event-claims/events/{posted['id']}", headers=host.headers)

    assert json_object(claiming)["owned"] is False
    assert json_object(await client.get(LAN_PAGE))["verified"] is False


async def test_a_convention_can_be_posted_by_its_city(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    posted = await post_listing(
        client,
        await create_staff(),
        STAFF_CONVENTION
        | BY_HAND
        | {
            "entryFeeCents": 5_500,
            "prizeCents": 100_000,
            "prizeBasis": "guaranteed",
            "description": "Cosplay contest.",
        },
    )

    assert json_object(posted, 201)["path"] == "/friday-cup"
    page = json_object(await client.get(LAN_PAGE))
    assert (page["game"], page["location"], page["date"]) == (
        "Conventions",
        "Columbus, OH",
        "January 4 - 6, 2030",
    )
    assert page["details"] == ["Cosplay contest."]
    assert page["fee_details"] == ["$55.00 per person", "$1,000.00 prize pool, guaranteed"]
    assert fake_nominatim.searches == []


async def test_staff_can_write_the_search_text(client: httpx.AsyncClient):
    text = {"seoTitle": "Friday Cup LAN", "seoDescription": "Ohio's biggest LAN."}

    await posted_listing(client, await create_staff(), STAFF_LAN | text | {"details": ["Bracket"]})

    page = json_object(await client.get(LAN_PAGE))
    assert (page["seo_title"], page["seo_description"]) == ("Friday Cup LAN", "Ohio's biggest LAN.")


# ---- tournaments -----------------------------------------------------------------------


async def test_a_tournament_staff_post_shows_right_away(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    form = STAFF_TOURNAMENT | {
        "gameMode": "hardpoint",
        "description": "Not shown, as there are bullets.",
        "details": ["Double elimination"],
        "feeDetails": ["Entry: a season pass"],
        "entryFeeCents": None,
        "endDate": "2030-01-05",
        "timezone": "America/New_York",
        "verified": True,
        "seoTitle": "Friday Cup Online",
    }

    posted = json_object(await post_listing(client, staff, form), 201)

    assert posted == {"id": posted["id"], "hosting": "listed", "path": "/friday-cup"}
    assert json_object(await client.get(TOURNAMENT_PAGE)) == {
        "event_id": posted["id"],
        "hosting": "listed",
        "bracket_public_id": None,
        "name": "Friday Cup",
        "description": "Not shown, as there are bullets.",
        "details": ["Double elimination"],
        "fee_details": ["Entry: a season pass"],
        "staff_fee_details": ["Entry: a season pass"],
        "host": None,
        "has_owner": False,
        "game": "Call of Duty",
        "game_title": "Black Ops 7",
        "game_mode": "Hardpoint",
        "platform": "pc_allowed",
        "team_size": "3v3",
        "best_of": 5,
        "regions": ["NA", "EU"],
        "skills": ["Amateur"],
        "starts_at": "2030-01-05T03:00:00Z",
        "end_date": "2030-01-05",
        "timezone": "America/New_York",
        "entry_fee_cents": None,
        "entry_fee_text": None,
        "prize_cents": None,
        "prize_basis": None,
        "prize_text": None,
        "url": "https://example.gg/friday-cup",
        "header_img": OTHER_HEADER,
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": True,
        "stage": "upcoming",
        "path": "/friday-cup",
        "seo_title": "Friday Cup Online",
        "seo_description": "3v3 Call of Duty tournament, January 4 - 5, 2030."
        " Not shown, as there are bullets.",
    }


async def test_every_wrong_field_of_a_tournament_is_reported_at_once(client: httpx.AsyncClient):
    refused = await post_listing(
        client,
        await create_staff(),
        STAFF_TOURNAMENT
        | {
            "game": "halo",
            "skills": ["Amateur", "Pro"],
            "endDate": "2030-01-06",
            "address": CONVENTION_CENTER_ADDRESS,
            "city": "Columbus",
        },
    )

    assert_refused_for(
        refused,
        {
            "game": ONLY_CALL_OF_DUTY,
            "skills": "The skills you entered can't be used. Enter it again.",
            "timezone": "Pick the timezone the last day is in.",
            "address": "A tournament has no address. Leave it out.",
            "city": "A tournament has no city. Leave it out.",
        },
    )


async def test_a_tournament_is_only_a_duplicate_of_a_tournament(client: httpx.AsyncClient):
    staff = await create_staff()
    lan = STAFF_LAN | BY_HAND | {"game": "call_of_duty"}
    json_object(await post_listing(client, staff, lan), 201)
    json_object(await post_listing(client, staff, STAFF_TOURNAMENT), 201)

    refused = await post_listing(client, staff, STAFF_TOURNAMENT)
    intended = await post_listing(client, staff, STAFF_TOURNAMENT | {"allowDuplicate": True})

    [problem] = json_object(refused, 422)["errors"]
    assert problem["field"] == "allowDuplicate"
    json_object(intended, 201)


# ---- bullets ---------------------------------------------------------------------------

WRITTEN = {"description": "Bring a pad.", "prizeCents": 100_000, "prizeBasis": "guaranteed"}
BUILT_DETAILS = ["Bring a pad.", "4v4"]
BUILT_FEES = ["$25.00 per player", "$1,000.00 prize pool, guaranteed"]


@pytest.mark.parametrize(
    ("bullets", "details", "fee_details"),
    [
        ({}, BUILT_DETAILS, BUILT_FEES),
        ({"details": [], "feeDetails": []}, BUILT_DETAILS, BUILT_FEES),
        ({"details": ["Double elimination"]}, ["Double elimination"], BUILT_FEES),
        ({"feeDetails": ["Venue Fee: $55"]}, BUILT_DETAILS, ["Venue Fee: $55"]),
        (
            {"details": ["Double elimination"], "feeDetails": ["Venue Fee: $55"]},
            ["Double elimination"],
            ["Venue Fee: $55"],
        ),
    ],
    ids=["none", "empty", "details", "fees", "both"],
)
async def test_bullets_are_shown_instead_of_what_theyre_about(
    client: httpx.AsyncClient,
    bullets: dict[str, list[str]],
    details: list[str],
    fee_details: list[str],
):
    form = STAFF_LAN | WRITTEN | {"entryFeeCents": 2_500} | bullets

    await posted_listing(client, await create_staff(), form)

    page = json_object(await client.get(LAN_PAGE))
    assert (page["details"], page["fee_details"]) == (details, fee_details)


async def test_an_older_listing_that_says_nothing_about_fees_isnt_shown_as_free(
    client: httpx.AsyncClient,
):
    lan = await create_lan(details=["Teams of four"])

    page = json_object(await client.get(f"/events/lans/{lan.slug}/information"))

    assert (page["details"], page["fee_details"]) == (["Teams of four"], [])


async def test_a_description_wins_over_detail_bullets_in_search_text(client: httpx.AsyncClient):
    await posted_listing(
        client, await create_staff(), STAFF_LAN | WRITTEN | {"details": ["Double elimination"]}
    )

    page = json_object(await client.get(LAN_PAGE))

    assert page["seo_description"].endswith("January 4 - 6, 2030. Bring a pad.")


# ---- what's refused --------------------------------------------------------------------

MISSING = {
    "name": "Give the event a name.",
    "startsAt": "Add when the event starts.",
    "externalUrl": "Add the link to where the event is run.",
    "entryFeeCents": "Add the entry fee per player, 0 if it's free, or a fee bullet.",
}
IN_PERSON_MISSING = MISSING | {
    "address": "Add where the event is held.",
    "endDate": "Pick the event's last day.",
}


@pytest.mark.parametrize(
    ("form", "problems"),
    [
        ({}, MISSING | {"eventType": "Pick what type of event this is."}),
        (
            {"eventType": "lan"},
            IN_PERSON_MISSING
            | {"game": "Pick one of the supported games.", "teamSize": "Pick a team size."},
        ),
        ({"eventType": "convention", "feeDetails": []}, IN_PERSON_MISSING),
        (
            {"eventType": "tournament"},
            MISSING
            | {
                "game": "Pick one of the supported games.",
                "teamSize": "Pick a team size.",
                "bestOf": "Pick a best of.",
                "regions": "Pick at least one region.",
                "skills": "Add at least one skill level.",
            },
        ),
    ],
    ids=["no type", "LAN", "convention", "tournament"],
)
async def test_every_missing_field_is_reported_at_once(
    client: httpx.AsyncClient, form: dict[str, Any], problems: dict[str, str]
):
    assert_refused_for(await post_listing(client, await create_staff(), form), problems)


async def test_every_wrong_field_is_reported_at_once(client: httpx.AsyncClient):
    staff = await create_staff()
    await posted_listing(client, staff, STAFF_CONVENTION)

    refused = await post_listing(
        client,
        staff,
        STAFF_CONVENTION
        | {
            "externalUrl": "http://example.gg",
            "details": ["x" * 301],
            "teamSize": "4v4",
            "gameMode": "slayer",
            "prizeCents": 100,
            "startsAt": "2020-01-05T03:00:00Z",
            "endDate": "2020-01-06",
            "reference": "made up",
            "timezone": "America/New_York",
        },
    )

    assert_refused_for(
        refused,
        {
            "externalUrl": "The external url you entered can't be used. Enter it again.",
            "details": "The details you entered can't be used. Enter it again.",
            "teamSize": "A convention has no team size. Leave it out.",
            "gameMode": "A convention has no game mode. Leave it out.",
            "prizeBasis": "Pick whether the prize pool is guaranteed or based on entrants.",
            "endDate": "This event is already over.",
            "reference": "That address can't be found any more. Search for it again.",
            "address": NEITHER_PICKED_NOR_BY_HAND,
            "allowDuplicate": '"Friday Cup" is already listed, at /friday-cup. If this is a'
            " different event, confirm that the duplicate is intended.",
        },
    )


@pytest.mark.parametrize("field", ["hostProfile", "hosting", "path", "addressMatch"])
async def test_a_field_staff_cant_set_is_refused(client: httpx.AsyncClient, field: str):
    form = STAFF_LAN | BY_HAND | {field: "listed"}

    refused = await post_listing(client, await create_staff(), form)

    assert refused.status_code == 422
    assert field in refused.text
    assert (await client.get(LAN_PAGE)).status_code == 404


# ---- dates -----------------------------------------------------------------------------


@pytest.mark.parametrize("timezone", [HONOLULU, KIRITIMATI])
async def test_a_lan_can_be_posted_until_its_last_day_is_over_at_the_venue(
    client: httpx.AsyncClient, timezone: str
):
    staff = await create_staff()
    today = clock.now().astimezone(ZoneInfo(timezone)).date()
    form = STAFF_LAN | BY_HAND | {"timezone": timezone, "startsAt": _start(today - 2 * DAY)}

    over = await post_listing(client, staff, form | {"endDate": str(today - DAY)})
    underway = await post_listing(client, staff, form | {"endDate": str(today)})

    assert_refused_for(over, {"endDate": "This event is already over."})
    json_object(underway, 201)
    assert json_object(await client.get(LAN_PAGE))["stage"] == "underway"


@pytest.mark.parametrize("timezone", [HONOLULU, KIRITIMATI])
async def test_a_tournament_can_be_posted_until_its_last_day_is_over(
    client: httpx.AsyncClient, timezone: str
):
    staff = await create_staff()
    today = clock.now().astimezone(ZoneInfo(timezone)).date()
    form = STAFF_TOURNAMENT | {"timezone": timezone, "startsAt": _start(today - 2 * DAY)}

    over = await post_listing(client, staff, form | {"endDate": str(today - DAY)})
    underway = await post_listing(client, staff, form | {"endDate": str(today)})

    assert_refused_for(over, {"endDate": "This event is already over."})
    json_object(underway, 201)
    assert json_object(await client.get(TOURNAMENT_PAGE))["stage"] == "underway"


async def test_a_tournament_that_started_needs_its_last_day(client: httpx.AsyncClient):
    form = STAFF_TOURNAMENT | {"startsAt": _start(clock.now().date() - DAY)}

    refused = await post_listing(client, await create_staff(), form)

    assert_refused_for(
        refused,
        {"endDate": "This tournament has already started. Add its last day if it isn't over yet."},
    )


def _start(day: date) -> str:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC).isoformat()


# ---- duplicates ------------------------------------------------------------------------


async def test_a_duplicate_is_only_posted_if_its_intended(client: httpx.AsyncClient):
    staff = await create_staff()
    await posted_listing(client, staff, STAFF_LAN)
    again = STAFF_LAN | BY_HAND | {"name": " friday CUP "}

    refused = await post_listing(client, staff, again)
    intended = await post_listing(client, staff, again | {"allowDuplicate": True})

    assert_refused_for(
        refused,
        {
            "allowDuplicate": '"Friday Cup" is already listed, at /friday-cup. If this is a'
            " different event, confirm that the duplicate is intended."
        },
    )
    assert json_object(intended, 201)["path"].startswith("/friday-cup-")
    assert len(json_list(await client.get("/events/lans/Halo"))) == 2


async def test_a_hosted_event_counts_as_a_duplicate(client: httpx.AsyncClient):
    host = await create_account("host")
    await posted_hosted(client, host, name="Friday Cup", eventType="lan", game="rocket_league")
    form = STAFF_LAN | BY_HAND | {"game": "rocket_league"}

    refused = await post_listing(client, await create_staff(), form)

    [problem] = json_object(refused, 422)["errors"]
    assert problem["field"] == "allowDuplicate"


@pytest.mark.parametrize(
    "different",
    [{"name": "Friday Cup 2"}, {"game": "rocket_league"}],
    ids=["name", "game"],
)
async def test_another_name_or_game_isnt_a_duplicate(
    client: httpx.AsyncClient, different: dict[str, str]
):
    staff = await create_staff()
    await posted_listing(client, staff, STAFF_LAN)
    await posted_listing(client, staff, STAFF_CONVENTION)

    json_object(await post_listing(client, staff, STAFF_LAN | BY_HAND | different), 201)


async def test_a_past_or_cancelled_event_isnt_a_duplicate(client: httpx.AsyncClient):
    staff = await create_staff()
    await lan_starting(-3 * DAY, name="Friday Cup")
    cancelled = await lan_starting(DAY, name="Friday Cup")
    json_object(await staff_cancel(client, cancelled.event_id, staff))

    json_object(await post_listing(client, staff, STAFF_LAN | BY_HAND), 201)


async def test_the_same_event_sent_twice_at_once_is_posted_once(client: httpx.AsyncClient):
    staff = await create_staff()

    tries = await asyncio.gather(
        *(post_listing(client, staff, STAFF_LAN | BY_HAND) for _ in range(2))
    )

    assert sorted(response.status_code for response in tries) == [201, 422]


async def test_the_same_event_posted_by_several_staff_at_once_is_posted_once(
    client: httpx.AsyncClient,
):
    everyone = [await create_staff() for _ in range(4)]

    tries = await asyncio.gather(
        *(post_listing(client, staff, STAFF_LAN | BY_HAND) for staff in everyone)
    )

    assert sorted(response.status_code for response in tries) == [201, 422, 422, 422]


# ---- what only hosts have to follow ----------------------------------------------------


async def test_staff_have_no_name_moderation_or_event_limit(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 0)
    fake_openai.flags_everything = True

    json_object(await post_listing(client, await create_staff(), STAFF_LAN | BY_HAND), 201)

    assert fake_openai.moderation_calls == 0


# ---- the address search ----------------------------------------------------------------


async def test_no_transaction_stays_open_while_the_address_is_looked_up(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    staff = await create_staff()
    reference = await reference_to(client, staff, CONVENTION_CENTER_ADDRESS)
    open_transactions = count_transactions_during_searches(fake_nominatim)

    json_object(await post_listing(client, staff, STAFF_LAN | {"reference": reference}), 201)

    assert open_transactions == [0]


async def test_nothing_is_posted_while_the_address_search_is_down(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    staff = await create_staff()
    reference = await reference_to(client, staff, CONVENTION_CENTER_ADDRESS)
    fake_nominatim.failing_status = 500

    refused = await post_listing(client, staff, STAFF_LAN | {"reference": reference})

    assert_refused(refused, 503, SEARCH_IS_DOWN)
    assert (await client.get(LAN_PAGE)).status_code == 404


# ---- Canada -----------------------------------------------------------------------------

VANCOUVER_ARENA: Place = WINDSOR_ARENA | {
    "osm_id": 23486105,
    "lat": "49.2778",
    "lon": "-123.1089",
    "display_name": "Rogers Arena, 800, Griffiths Way, Vancouver, British Columbia, Canada",
    "address": {"city": "Vancouver", "ISO3166-2-lvl4": "CA-BC", "country_code": "ca"},
}


async def test_staff_post_a_lan_at_a_canadian_match(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    fake_nominatim.places[WINDSOR_ARENA_ADDRESS] = [WINDSOR_ARENA]

    await posted_listing(
        client, await create_staff(), STAFF_LAN | {"address": WINDSOR_ARENA_ADDRESS}
    )

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["lat"], page["long"], page["pin_is_approximate"]) == (
        "Windsor, ON",
        42.3178,
        -82.9242,
        False,
    )


async def test_a_canadian_lans_dates_are_in_its_own_timezone(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    fake_nominatim.places["800 Griffiths Way"] = [VANCOUVER_ARENA]
    # 9 PM on the 4th in Vancouver, and already the 5th in Windsor.
    one_evening = {"startsAt": "2030-01-05T05:00:00Z", "endDate": "2030-01-04"}

    await posted_listing(
        client,
        await create_staff(),
        STAFF_LAN | {"address": "800 Griffiths Way"} | one_evening,
    )

    page = json_object(await client.get(LAN_PAGE))
    assert (page["location"], page["date"]) == ("Vancouver, BC", "January 4, 2030")


@pytest.mark.parametrize("state", ["ZZ", "Ontario", "JAL"])
async def test_staff_cant_enter_a_state_of_another_country(client: httpx.AsyncClient, state: str):
    form = STAFF_LAN | BY_HAND | {"state": state}

    refused = await post_listing(client, await create_staff(), form)

    problems = {error["field"]: error["message"] for error in json_object(refused, 422)["errors"]}
    assert problems["state"] == "The state you entered can't be used. Enter it again."


async def test_a_host_cant_use_a_canadian_match_staff_found(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    host = await create_account("host")
    fake_nominatim.places[WINDSOR_ARENA_ADDRESS] = [WINDSOR_ARENA]
    reference = await reference_to(
        client, await create_staff(), WINDSOR_ARENA_ADDRESS, search=search_address_as_staff
    )
    draft_id = await draft_of(client, host, HOSTED_LAN)
    published_id = await published(client, host, LISTED_LAN)

    picked = await pick_address(client, host, draft_id, WINDSOR_ARENA_ADDRESS, reference)
    moved = await change_address(client, host, published_id, WINDSOR_ARENA_ADDRESS, reference)

    for refused in (picked, moved):
        assert_refused_for(
            refused, {"reference": "That address can't be found any more. Search for it again."}
        )


async def test_a_host_cant_enter_a_province(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await draft_of(client, host, LISTED_LAN)

    refused = await save(client, host, draft_id, city="Windsor", state="ON")

    assert refused.status_code == 422
    assert "Pick a state, such as OH." in refused.text


# ---- afterwards ------------------------------------------------------------------------


async def test_a_post_is_in_the_audit_log(client: httpx.AsyncClient):
    staff = await create_staff()

    await post_listing(client, staff, {"eventType": "lan"})
    posted = await posted_listing(client, staff, STAFF_LAN)

    assert await staff_actions_logged("event_post") == [
        (
            staff.email,
            {"event_id": posted["id"], "event_name": "Friday Cup", "path": "/friday-cup"},
        )
    ]


async def test_staff_change_the_images_of_a_listing_with_no_owner(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    staff = await create_staff(can_manage_money=False)
    posted = await posted_listing(client, staff, STAFF_LAN | {"verified": True})

    async def shown_images() -> list[str]:
        page = json_object(await client.get(LAN_PAGE))
        return [page["banner_img"], page["header_img"]]

    uploads = [await uploaded_to_event(client, staff, posted["id"], image) for image in IMAGES]
    assert await shown_images() == uploads
    for image in IMAGES:
        json_object(await remove_event_image(client, staff, posted["id"], image))
    assert await shown_images() == [DEFAULT_BANNER, LAN_HEADER]
    assert storage.files == {}


async def test_changing_an_image_of_a_listing_with_no_owner_is_logged(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    staff = await create_staff(can_manage_money=False)
    posted = await posted_listing(client, staff, STAFF_LAN)
    event = {"event_id": posted["id"], "event_name": "Friday Cup"}

    banner = await uploaded_to_event(client, staff, posted["id"], "banner")
    json_object(await remove_event_image(client, staff, posted["id"], "banner"))

    assert await staff_actions_logged("event_edit") == [
        (staff.email, event | {"old_banner": None, "new_banner": banner}),
        (staff.email, event | {"old_banner": banner, "new_banner": None}),
    ]
