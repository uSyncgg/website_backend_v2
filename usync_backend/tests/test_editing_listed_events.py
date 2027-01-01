import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.core import clock
from tests.support.accounts import Account, create_account, create_staff, make_staff, set_verified
from tests.support.address_search import (
    NEITHER_PICKED_NOR_BY_HAND,
    SEARCH_IS_DOWN,
    change_address,
    count_transactions_during_searches,
    next_lookup_in,
    reference_to,
    search_address_as_staff,
)
from tests.support.audit_log import logged_details, staff_actions_logged
from tests.support.event_drafts import LISTED_CONVENTION, LISTED_LAN, LISTED_TOURNAMENT, published
from tests.support.event_images import remove_event_image, uploaded_to_event
from tests.support.event_permissions import ACTIONS, ALLOWED, build_world
from tests.support.fake_nominatim import (
    CONVENTION_CENTER_ADDRESS,
    WINDSOR_ARENA,
    WINDSOR_ARENA_ADDRESS,
    WRIGLEY_FIELD,
    FakeNominatim,
)
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe
from tests.support.fake_supabase import FakeSupabase
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listed_brackets import create_bracket
from tests.support.listings import autumn_league
from tests.support.notifications import told_of_staff
from tests.support.outside_services import finish_background_tasks
from tests.support.passes import Lan, add_tier, buy_pass, create_lan
from tests.support.responses import assert_refused, assert_refused_for, json_object
from tests.support.staff_listings import (
    BY_HAND,
    ONLY_STAFF,
    STAFF_CONVENTION,
    STAFF_LAN,
    STAFF_TOURNAMENT,
    as_it_is,
    edit_listing,
    post_listing,
    posted_listing,
)
from tests.support.tournaments import ONLY_CALL_OF_DUTY, make_older_tournament
from tests.support.whole_events import (
    DAY,
    cached_listings_with,
    cancel,
    lan_starting,
    staff_cancel,
    start_in,
)

# An event owner and uSync staff changing a listed event once it's posted. Who may, and in which
# stage, is in the event permission and stage tables.

NEW_ADDRESS = "1060 W Addison St"
BULLETS = {"details": ["Double elimination"], "feeDetails": ["Venue Fee: $55"]}


async def lan_page(client: httpx.AsyncClient) -> dict[str, Any]:
    return json_object(await client.get(LAN_PAGE))


async def tournament_page(client: httpx.AsyncClient) -> dict[str, Any]:
    return json_object(await client.get(TOURNAMENT_PAGE))


async def staff_posted(client: httpx.AsyncClient, form: dict[str, Any]) -> str:
    """The id of a listing with no owner, held in Columbus by hand if it's in person."""

    place = BY_HAND if "address" in form else {}
    posted = json_object(await post_listing(client, await create_staff(), form | place), 201)
    event_id: str = posted["id"]
    return event_id


@pytest.fixture
async def host() -> Account:
    return await create_account("host")


# ---- what an owner changes ---------------------------------------------------------------


async def test_an_owner_changes_everything_about_their_tournament(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_TOURNAMENT)
    before = await tournament_page(client)

    edited = await edit_listing(
        client,
        host,
        event_id,
        name=" Saturday Cup ",
        description="Bring a friend.",
        startsAt="2030-02-02T03:00:00Z",
        endDate="2030-02-02",
        timezone="America/New_York",
        gameTitle="black_ops_7",
        gameMode="hardpoint",
        teamSize="4v4",
        platform="console_only",
        bestOf=3,
        regions=["ALL"],
        skills=["Expert", "Master"],
        externalUrl="https://example.gg/saturday-cup",
        entryFeeCents=500,
        prizeCents=100_000,
        prizeBasis="guaranteed",
    )

    assert json_object(edited) == {"id": event_id, "hosting": "listed", "path": "/friday-cup"}
    assert await tournament_page(client) == before | {
        "name": "Saturday Cup",
        "description": "Bring a friend.",
        "details": ["Bring a friend.", "4v4"],
        "fee_details": ["$5.00 per player", "$1,000.00 prize pool, guaranteed"],
        "starts_at": "2030-02-02T03:00:00Z",
        "end_date": "2030-02-02",
        "timezone": "America/New_York",
        "game_mode": "Hardpoint",
        "team_size": "4v4",
        "platform": "console_only",
        "best_of": 3,
        "regions": ["ALL"],
        "skills": ["Expert", "Master"],
        "url": "https://example.gg/saturday-cup",
        "entry_fee_cents": 500,
        "prize_cents": 100_000,
        "prize_basis": "guaranteed",
        "seo_title": "Saturday Cup - Call of Duty",
        "seo_description": "4v4 Call of Duty tournament, February 1 - 2, 2030. Bring a friend.",
    }


async def test_an_owner_changes_a_lans_dates_game_and_team_size(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_LAN)
    before = await lan_page(client)

    json_object(
        await edit_listing(
            client,
            host,
            event_id,
            startsAt="2030-03-01T17:00:00Z",
            endDate="2030-03-03",
            game="rocket_league",
            teamSize="3v3",
        )
    )

    page = await lan_page(client)
    assert (page["date"], page["game"], page["details"]) == (
        "March 1 - 3, 2030",
        "Rocket League",
        ["3v3"],
    )
    for unchanged in ("name", "location", "lat", "long", "url", "fee_details", "path"):
        assert page[unchanged] == before[unchanged]


@pytest.mark.parametrize("form", [LISTED_LAN, LISTED_CONVENTION, LISTED_TOURNAMENT])
async def test_sending_an_event_back_as_it_is_changes_nothing(
    client: httpx.AsyncClient, host: Account, form: dict[str, Any]
):
    event_id = await published(client, host, form)
    before = await as_it_is(client, event_id)
    sent = {
        field: before[field]
        for field in [
            "name",
            "description",
            "startsAt",
            "endDate",
            "timezone",
            "game",
            "teamSize",
            "externalUrl",
            "entryFeeCents",
            "prizeCents",
            "prizeBasis",
            "details",
            "feeDetails",
            "address",
            "city",
            "state",
            "gameTitle",
            "gameMode",
            "platform",
            "bestOf",
            "verified",
            "seoTitle",
            "seoDescription",
        ]
    }
    if form is LISTED_TOURNAMENT:
        sent |= {"regions": before["regions"], "skills": before["skills"]}
    staff = await create_staff()

    for account in (host, staff):
        json_object(await edit_listing(client, account, event_id, **sent))
        json_object(await edit_listing(client, account, event_id))

    assert await as_it_is(client, event_id) == before
    assert await staff_actions_logged("event_edit") == []
    assert await told_of_staff(client, host) == []


async def test_a_prize_and_last_day_can_be_taken_away(client: httpx.AsyncClient, host: Account):
    form = {"prizeCents": 500, "prizeBasis": "guaranteed"} | {
        "endDate": "2030-01-06",
        "timezone": "America/New_York",
    }
    event_id = await published(client, host, LISTED_TOURNAMENT | form)

    json_object(await edit_listing(client, host, event_id, **dict.fromkeys(form)))

    page = await tournament_page(client)
    assert [page[field] for field in ("prize_cents", "prize_basis", "end_date", "timezone")] == [
        None
    ] * 4


async def test_an_edit_shows_in_the_cached_listings_right_away(
    client: httpx.AsyncClient, host: Account
):
    await set_verified(host)
    lan = Lan(uuid.UUID(await published(client, host, LISTED_LAN)), "friday-cup")
    assert await cached_listings_with(client, lan) == {"game", "type", "sitemap"}

    json_object(await edit_listing(client, host, lan.event_id, name="Saturday Cup"))

    [listed] = json_object(await client.get("/events/Halo/verified"))["lan_events"]
    assert listed["name"] == "Saturday Cup"
    json_object(await edit_listing(client, host, lan.event_id, game="rocket_league"))
    assert "game" not in await cached_listings_with(client, lan)


@pytest.mark.parametrize("field", ["eventType", "path", "hosting", "hostProfile", "addressMatch"])
async def test_the_type_and_url_cant_change(client: httpx.AsyncClient, host: Account, field: str):
    event_id = await published(client, host, LISTED_LAN)
    before = await as_it_is(client, event_id)

    for account in (host, await create_staff()):
        refused = await edit_listing(
            client, account, event_id, **{field: "tournament", "name": "New"}
        )
        assert refused.status_code == 422
        assert field in refused.text

    assert await as_it_is(client, event_id) == before


# ---- what's refused ----------------------------------------------------------------------


async def test_every_problem_is_reported_at_once_and_nothing_changes(
    client: httpx.AsyncClient, host: Account, fake_openai: FakeOpenAI
):
    event_id = await published(client, host, LISTED_TOURNAMENT)
    before = await as_it_is(client, event_id)
    fake_openai.flags_everything = True

    refused = await edit_listing(
        client,
        host,
        event_id,
        name="Flagged Cup",
        description="Fine, but not saved.",
        startsAt="2020-01-05T03:00:00Z",
        endDate="2030-01-06",
        externalUrl="http://example.gg",
        entryFeeCents=None,
        prizeCents=100,
        game="halo",
        teamSize="4v3",
        bestOf=2,
        regions=["ALL", "NA"],
        skills=["Pro"],
        address="400 N High St",
        verified=True,
    )

    assert_refused_for(
        refused,
        {
            "name": "This event name is not allowed. Please choose another.",
            "startsAt": "This start time has already passed. Pick a later one.",
            "timezone": "Pick the timezone the last day is in.",
            "externalUrl": "The external url you entered can't be used. Enter it again.",
            "entryFeeCents": "Add the entry fee per player, 0 if it's free, or a fee bullet.",
            "prizeBasis": "Pick whether the prize pool is guaranteed or based on entrants.",
            "game": ONLY_CALL_OF_DUTY,
            "teamSize": "Both sides need the same team size.",
            "bestOf": "Best of has to be odd.",
            "regions": "Pick either all regions or specific ones, not both.",
            "skills": "The skills you entered can't be used. Enter it again.",
            "address": "A tournament has no address. Leave it out.",
            "verified": ONLY_STAFF,
        },
    )
    assert await as_it_is(client, event_id) == before


async def test_what_every_event_needs_cant_be_emptied(client: httpx.AsyncClient, host: Account):
    event_id = await published(client, host, LISTED_LAN)
    emptied = dict.fromkeys(
        ("name", "startsAt", "endDate", "externalUrl", "entryFeeCents", "game", "teamSize")
    )

    assert_refused_for(
        await edit_listing(client, host, event_id, **emptied, address=None),
        {
            "name": "Give the event a name.",
            "startsAt": "Add when the event starts.",
            "endDate": "Pick the event's last day.",
            "externalUrl": "Add the link to where the event is run.",
            "entryFeeCents": "Add the entry fee per player, 0 if it's free, or a fee bullet.",
            "game": "Pick one of the supported games.",
            "teamSize": "Pick a team size.",
            "address": "Add where the event is held.",
        },
    )


async def test_a_convention_has_no_game_or_team_size(client: httpx.AsyncClient, host: Account):
    event_id = await published(client, host, LISTED_CONVENTION)

    assert_refused_for(
        await edit_listing(client, host, event_id, game="halo", teamSize="4v4"),
        {
            "game": "A convention has no game. Leave it out.",
            "teamSize": "A convention has no team size. Leave it out.",
        },
    )


async def test_an_older_tournament_can_be_fixed_without_following_todays_rules(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_TOURNAMENT)
    await make_older_tournament(event_id, game="halo", skills=["Pro"])

    json_object(await edit_listing(client, host, event_id, name="Friday Cop", bestOf=3))

    page = await tournament_page(client)
    assert (page["name"], page["best_of"], page["game"], page["skills"]) == (
        "Friday Cop",
        3,
        "Halo",
        ["Pro"],
    )
    json_object(
        await edit_listing(
            client, host, event_id, game="call_of_duty", gameTitle="black_ops_7", skills=["Expert"]
        )
    )
    page = await tournament_page(client)
    assert (page["game"], page["skills"]) == ("Call of Duty", ["Expert"])


async def test_an_older_listing_without_a_fee_can_have_its_name_fixed(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner, path="/friday-cup")

    json_object(await edit_listing(client, owner, lan.event_id, name="Friday Cup"))

    page = await lan_page(client)
    assert (page["name"], page["fee_details"], page["location"]) == ("Friday Cup", [], "Testville")


# ---- names -------------------------------------------------------------------------------


async def test_only_an_owners_new_name_is_moderated(
    client: httpx.AsyncClient, host: Account, fake_openai: FakeOpenAI
):
    event_id = await published(client, host, LISTED_LAN)
    fake_openai.flags_everything = True
    asked = fake_openai.moderation_calls

    json_object(await edit_listing(client, host, event_id, name="Friday Cup", description="New"))
    json_object(await edit_listing(client, await create_staff(), event_id, name="Saturday Cup"))
    assert fake_openai.moderation_calls == asked
    refused = await edit_listing(client, host, event_id, name="Sunday Cup")

    assert_refused_for(refused, {"name": "This event name is not allowed. Please choose another."})
    assert (await lan_page(client))["name"] == "Saturday Cup"


async def test_a_strangers_name_isnt_moderated(
    client: httpx.AsyncClient, host: Account, fake_openai: FakeOpenAI
):
    event_id = await published(client, host, LISTED_LAN)
    asked = fake_openai.moderation_calls

    refused = await edit_listing(client, await create_account("host"), event_id, name="Mine")

    assert_refused(refused, 404, "Event not found.")
    assert fake_openai.moderation_calls == asked


# ---- bullets and fees --------------------------------------------------------------------


async def claimed_with_bullets(client: httpx.AsyncClient, owner: Account, **fields: Any) -> Lan:
    """A LAN at LAN_PAGE that uSync staff posted with BULLETS, and someone has since claimed."""

    return await create_lan(
        owner=owner,
        path="/friday-cup",
        team_size=4,
        details=BULLETS["details"],
        fee_details=BULLETS["feeDetails"],
        **fields,
    )


async def test_an_owner_rewrites_usyncs_bullets(client: httpx.AsyncClient, host: Account):
    lan = await claimed_with_bullets(client, host)

    json_object(
        await edit_listing(
            client, host, lan.event_id, details=["Swiss"], feeDetails=["Door: $10", "Pit: $5"]
        )
    )

    page = await lan_page(client)
    assert (page["details"], page["fee_details"]) == (["Swiss"], ["Door: $10", "Pit: $5"])


@pytest.mark.parametrize("nothing", [None, []])
async def test_an_owners_description_and_fee_show_once_the_bullets_are_gone(
    client: httpx.AsyncClient, host: Account, nothing: None | list[str]
):
    lan = await claimed_with_bullets(client, host)
    json_object(await edit_listing(client, host, lan.event_id, description="Bring a pad."))
    assert (await lan_page(client))["details"] == BULLETS["details"]

    refused = await edit_listing(client, host, lan.event_id, details=nothing, feeDetails=nothing)
    assert_refused_for(
        refused, {"entryFeeCents": "Add the entry fee per player, 0 if it's free, or a fee bullet."}
    )
    json_object(
        await edit_listing(
            client, host, lan.event_id, details=nothing, feeDetails=nothing, entryFeeCents=2_500
        )
    )

    page = await lan_page(client)
    assert (page["details"], page["fee_details"]) == (
        ["Bring a pad.", "4v4"],
        ["$25.00 per player"],
    )


# ---- the start ---------------------------------------------------------------------------


async def test_an_owner_cant_move_the_start_once_the_event_has_begun(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await lan_starting(-DAY, days=5, owner=owner)
    before = await as_it_is(client, lan.event_id)

    refused = await edit_listing(
        client, owner, lan.event_id, startsAt=(clock.now() + DAY).isoformat(), name="New"
    )

    assert_refused(
        refused,
        409,
        "This event has started, so only uSync can move its start. Contact uSync support.",
    )
    assert await as_it_is(client, lan.event_id) == before
    # The rest can still change, with the start sent back as it is.
    json_object(
        await edit_listing(client, owner, lan.event_id, startsAt=before["startsAt"], name="New")
    )


async def test_staff_correct_the_dates_of_an_event_thats_over(
    client: httpx.AsyncClient, host: Account
):
    lan = await lan_starting(-10 * DAY, days=2, host=host)
    first_day = (clock.now() - 20 * DAY).date()

    json_object(
        await edit_listing(
            client,
            await create_staff(can_manage_money=False),
            lan.event_id,
            startsAt=f"{first_day}T12:00:00Z",
            endDate=str(first_day + DAY),
        )
    )

    now = await as_it_is(client, lan.event_id)
    assert (now["startsAt"], now["endDate"], now["stage"]) == (
        f"{first_day}T12:00:00Z",
        str(first_day + DAY),
        "complete",
    )


@pytest.mark.parametrize("form", [LISTED_LAN, LISTED_TOURNAMENT])
async def test_an_event_cant_end_before_it_starts(
    client: httpx.AsyncClient, host: Account, form: dict[str, Any]
):
    timezone = {} if "address" in form else {"timezone": "America/New_York"}
    event_id = await published(client, host, form | {"endDate": "2030-01-06"} | timezone)
    problem = {"endDate": "The event can't end before the day it starts."}

    for changes in (
        {"startsAt": "2030-01-07T12:00:00Z"},
        {"endDate": "2030-01-03"},
        {"startsAt": "2030-02-02T12:00:00Z", "endDate": "2030-02-01"},
    ):
        for account in (host, await create_staff()):
            refused = await edit_listing(client, account, event_id, **changes)
            assert_refused_for(refused, problem)

    # 11 PM on the last day in New York, though it's already the next day in UTC.
    json_object(await edit_listing(client, host, event_id, startsAt="2030-01-07T04:00:00Z"))


async def test_a_last_day_needs_its_timezone(client: httpx.AsyncClient, host: Account):
    event_id = await published(
        client,
        host,
        LISTED_TOURNAMENT | {"endDate": "2030-01-06", "timezone": "America/New_York"},
    )

    refused = await edit_listing(client, host, event_id, timezone=None)

    assert_refused_for(refused, {"timezone": "Pick the timezone the last day is in."})


# ---- a staff-built bracket ---------------------------------------------------------------


async def test_the_game_and_team_size_cant_change_once_a_lan_has_a_bracket(
    client: httpx.AsyncClient, host: Account
):
    staff = await create_staff()
    lan = await create_lan(host=host, last_day=(datetime(2030, 1, 3)).date())
    await add_tier(lan, requires_team=True, team_size=2)
    bracket_id = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    assert (await as_it_is(client, lan.event_id))["hasStaffBuiltBracket"] is True

    for account in (host, staff):
        refused = await edit_listing(
            client, account, lan.event_id, game="rocket_league", teamSize="4v4"
        )
        assert_refused_for(
            refused,
            {
                "game": "uSync staff built a bracket for this LAN, so its game can't change.",
                "teamSize": "uSync staff built a bracket for this LAN, so its team size can't"
                " change.",
            },
        )
        late = await edit_listing(client, account, lan.event_id, startsAt="2030-01-04T18:00:00Z")
        assert_refused_for(late, {"endDate": "The event can't end before the day it starts."})
    json_object(
        await edit_listing(
            client,
            host,
            bracket_id,
            startsAt="2030-01-02T18:00:00Z",
            game="halo",
            teamSize="2v2",
            name="Renamed",
        )
    )

    page = json_object(await client.get(f"/brackets/{bracket_id}"))
    assert (page["name"], page["teamSize"]) == ("Renamed", "2v2")
    assert datetime.fromisoformat(page["startsAt"]) == datetime(2030, 1, 2, 18, tzinfo=UTC)


async def test_selling_passes_doesnt_block_an_edit_or_email_buyers(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend, host: Account
):
    lan = await create_lan(host=host)
    await buy_pass(client, fake_stripe, await add_tier(lan))
    await finish_background_tasks()
    emails = len(fake_resend.emails)

    json_object(
        await edit_listing(client, await create_staff(), lan.event_id, startsAt="2030-01-01T20:00Z")
    )

    assert (await as_it_is(client, lan.event_id))["paidPasses"] == 1
    await finish_background_tasks()
    assert len(fake_resend.emails) == emails


# ---- verified and search text ------------------------------------------------------------


async def test_staff_verify_an_event_with_no_host(client: httpx.AsyncClient):
    staff, event_id = await create_staff(), await staff_posted(client, STAFF_CONVENTION)

    for verified in (True, False):
        json_object(await edit_listing(client, staff, event_id, verified=verified))
        assert (await lan_page(client))["verified"] is verified
    refused = await edit_listing(client, staff, event_id, verified=None)

    assert_refused_for(refused, {"verified": "Say whether the event is verified."})


async def test_an_event_with_a_host_is_verified_only_if_its_host_is(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_LAN)

    refused = await edit_listing(client, await create_staff(), event_id, verified=True)

    assert_refused_for(
        refused, {"verified": "This event is verified if its host is. Leave it out."}
    )
    await set_verified(host)
    assert (await as_it_is(client, event_id))["verified"] is True


async def test_only_staff_write_the_search_text(client: httpx.AsyncClient, host: Account):
    event_id = await published(client, host, LISTED_LAN)
    text = {"seoTitle": "The Friday Cup", "seoDescription": "Ohio's biggest LAN."}

    refused = await edit_listing(client, host, event_id, **text)
    assert_refused_for(refused, dict.fromkeys(text, ONLY_STAFF))

    staff = await create_staff()
    json_object(await edit_listing(client, staff, event_id, **text))
    page = await lan_page(client)
    assert (page["seo_title"], page["seo_description"]) == tuple(text.values())
    json_object(await edit_listing(client, staff, event_id, seoTitle="", seoDescription=None))
    assert (await lan_page(client))["seo_title"] == "Friday Cup - Halo"


# ---- where it's held ---------------------------------------------------------------------


@pytest.mark.parametrize("by_staff", [True, False])
async def test_a_lan_moves_to_a_picked_match_along_with_its_dates(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account, by_staff: bool
):
    fake_nominatim.places[NEW_ADDRESS] = [WRIGLEY_FIELD]
    event_id = await published(client, host, LISTED_LAN)
    account = await create_staff() if by_staff else host
    reference = await reference_to(client, account, NEW_ADDRESS)
    await next_lookup_in(timedelta(0))
    open_transactions = count_transactions_during_searches(fake_nominatim)

    json_object(
        await edit_listing(
            client,
            account,
            event_id,
            address=NEW_ADDRESS,
            reference=reference,
            startsAt="2030-02-02T05:30:00Z",
            endDate="2030-02-01",
        )
    )

    assert open_transactions == [0]
    page = await lan_page(client)
    # Its last day is judged in Chicago, where the start is still February 1.
    assert (page["location"], page["date"], page["lat"]) == (
        "Chicago, IL",
        "February 1, 2030",
        41.9481,
    )
    now = await as_it_is(client, event_id)
    assert (now["address"], now["matchedAddress"], now["timezone"]) == (
        NEW_ADDRESS,
        WRIGLEY_FIELD["display_name"],
        "America/Chicago",
    )


async def test_a_new_address_alone_keeps_the_local_start_and_last_day(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account
):
    fake_nominatim.places[NEW_ADDRESS] = [WRIGLEY_FIELD]
    event_id = await published(client, host, LISTED_LAN)
    reference = await reference_to(client, host, NEW_ADDRESS)
    await next_lookup_in(timedelta(0))

    json_object(
        await edit_listing(client, host, event_id, address=NEW_ADDRESS, reference=reference)
    )

    now = await as_it_is(client, event_id)
    # 10 PM in Columbus, then in Chicago.
    assert (now["startsAt"], now["endDate"]) == ("2030-01-05T04:00:00Z", LISTED_LAN["endDate"])


CHICAGO = {
    "address": "1 Main St",
    "city": "Chicago",
    "state": "IL",
    "timezone": "America/Chicago",
}


async def test_a_start_sent_with_a_new_address_is_that_moment_even_if_it_hasnt_changed(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_LAN)

    for starts_at in (LISTED_LAN["startsAt"], "2030-01-05T20:00:00Z"):
        json_object(await edit_listing(client, host, event_id, startsAt=starts_at, **CHICAGO))
        assert (await as_it_is(client, event_id))["startsAt"] == starts_at
        json_object(
            await edit_listing(
                client,
                host,
                event_id,
                timezone="America/New_York",
                startsAt=LISTED_LAN["startsAt"],
            )
        )


@pytest.mark.parametrize(
    ("starts_at", "moved"),
    [
        # 2:30 AM on the day it's skipped in Denver, so 3:30 AM.
        ("2030-03-10T09:30:00Z", "2030-03-10T09:30:00Z"),
        # 1:30 AM on the day it comes twice in Denver: the first.
        ("2030-11-03T08:30:00Z", "2030-11-03T07:30:00Z"),
        # An hour later, once the clocks have changed.
        ("2030-11-03T09:30:00Z", "2030-11-03T09:30:00Z"),
    ],
    ids=["skipped", "comes twice", "after"],
)
async def test_a_local_start_the_clocks_skip_or_repeat_still_moves(
    client: httpx.AsyncClient, host: Account, starts_at: str, moved: str
):
    event_id = await published(client, host, LISTED_LAN | {"endDate": "2030-12-01"})
    # Phoenix doesn't change its clocks.
    phoenix = CHICAGO | {"city": "Phoenix", "state": "AZ", "timezone": "America/Phoenix"}
    json_object(await edit_listing(client, host, event_id, startsAt=starts_at, **phoenix))

    json_object(await edit_listing(client, host, event_id, timezone="America/Denver"))

    now = await as_it_is(client, event_id)
    assert (now["startsAt"], now["endDate"]) == (moved, "2030-12-01")


async def test_an_owner_cant_give_a_lan_a_place_where_it_has_started_or_ended_too_early(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_LAN)
    json_object(await edit_listing(client, host, event_id, **CHICAGO))
    # 11:30 PM on the 5th in Chicago, which is already the 6th in Columbus.
    late = "2030-01-06T05:30:00Z"
    json_object(await edit_listing(client, host, event_id, startsAt=late, endDate="2030-01-05"))
    before = await as_it_is(client, event_id)

    kept_moment = await edit_listing(
        client, host, event_id, timezone="America/New_York", startsAt=late
    )
    ends_earlier = await edit_listing(
        client, host, event_id, timezone="America/New_York", endDate="2030-01-04"
    )

    assert_refused_for(
        kept_moment,
        {"address": "In this address's timezone, the event would end before the day it starts."},
    )
    assert_refused_for(ends_earlier, {"endDate": "The event can't end before the day it starts."})
    assert await as_it_is(client, event_id) == before
    # Nuuk's clocks skip the last hour of March 30, so 11:30 PM there is already the 31st.
    skipped = {"startsAt": "2030-03-31T04:30:00Z", "endDate": "2030-03-30"}
    json_object(await edit_listing(client, host, event_id, **skipped))
    kept_local_time = await edit_listing(client, host, event_id, timezone="America/Nuuk")
    assert_refused_for(
        kept_local_time,
        {"address": "In this address's timezone, the event would end before the day it starts."},
    )
    await start_in(event_id, timedelta(minutes=30))
    before = await as_it_is(client, event_id)

    passed = await edit_listing(
        client, host, event_id, timezone="America/New_York", name=" ", endDate="2030-01-06"
    )

    assert_refused_for(
        passed,
        {
            "name": "Give the event a name.",
            "address": "In this address's timezone, the event's start has already passed.",
        },
    )
    assert await as_it_is(client, event_id) == before


@pytest.mark.parametrize("sends_start", [False, True])
async def test_only_staff_move_a_started_lan_to_another_timezone(
    client: httpx.AsyncClient, host: Account, sends_start: bool
):
    event_id = await published(client, host, LISTED_LAN)
    await start_in(event_id, -DAY)
    before = await as_it_is(client, event_id)
    sent = CHICAGO | ({"startsAt": before["startsAt"]} if sends_start else {})

    refused = await edit_listing(client, host, event_id, **sent)

    assert_refused(
        refused,
        409,
        "This event has started, so only uSync can move its start. Contact uSync support.",
    )
    assert await as_it_is(client, event_id) == before
    # Detroit's clocks are the same as Columbus's, so its owner can still move it there.
    detroit = CHICAGO | {"city": "Detroit", "state": "MI", "timezone": "America/Detroit"}
    json_object(await edit_listing(client, host, event_id, **detroit))
    assert (await as_it_is(client, event_id))["startsAt"] == before["startsAt"]

    json_object(await edit_listing(client, await create_staff(), event_id, **sent))

    now = datetime.fromisoformat((await as_it_is(client, event_id))["startsAt"])
    moved_by = timedelta(0) if sends_start else timedelta(hours=1)
    assert now == datetime.fromisoformat(before["startsAt"]) + moved_by


async def test_a_place_entered_by_hand_can_change_one_part_at_a_time(client: httpx.AsyncClient):
    staff, event_id = await create_staff(), await staff_posted(client, STAFF_LAN)

    json_object(await edit_listing(client, staff, event_id, city="Dayton"))
    json_object(await edit_listing(client, staff, event_id, address="1 Main St"))
    json_object(await edit_listing(client, staff, event_id, timezone="America/Detroit"))

    now = await as_it_is(client, event_id)
    assert [now[field] for field in ("address", "city", "state", "location", "timezone")] == [
        "1 Main St",
        "Dayton",
        "OH",
        "Dayton, OH",
        "America/Detroit",
    ]


async def test_a_picked_match_isnt_left_behind_by_part_of_a_new_place(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_LAN)
    before = await as_it_is(client, event_id)

    alone = await edit_listing(client, host, event_id, address="1 Main St")
    part = await edit_listing(client, host, event_id, address="1 Main St", city="Dayton")

    assert_refused_for(alone, {"address": NEITHER_PICKED_NOR_BY_HAND})
    assert_refused_for(part, {"state": "Pick the state.", "timezone": "Pick the timezone."})
    assert await as_it_is(client, event_id) == before


async def test_an_address_that_cant_be_looked_up_changes_nothing(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account
):
    event_id = await published(client, host, LISTED_LAN)
    before = await as_it_is(client, event_id)

    unknown = await edit_listing(client, host, event_id, reference="made up", bestOf=3)
    reference = await reference_to(client, host, CONVENTION_CENTER_ADDRESS)
    await next_lookup_in(timedelta(0))
    fake_nominatim.failing_status = 500
    down = await edit_listing(client, host, event_id, reference=reference, name="New")

    assert_refused_for(
        unknown,
        {
            "reference": "That address can't be found any more. Search for it again.",
            "bestOf": "A LAN has no best of. Leave it out.",
        },
    )
    assert_refused(down, 503, SEARCH_IS_DOWN)
    assert await as_it_is(client, event_id) == before


async def test_only_staff_move_a_lan_to_canada(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account
):
    fake_nominatim.places[WINDSOR_ARENA_ADDRESS] = [WINDSOR_ARENA]
    event_id = await published(client, host, LISTED_LAN)
    staff = await create_staff()
    reference = await reference_to(
        client, staff, WINDSOR_ARENA_ADDRESS, search=search_address_as_staff
    )
    picked = {"address": WINDSOR_ARENA_ADDRESS, "reference": reference}
    by_hand = {"address": "1 Main St", "city": "Windsor", "state": "ON"} | {
        "timezone": "America/Toronto"
    }
    await next_lookup_in(timedelta(0))

    assert_refused_for(
        await edit_listing(client, host, event_id, **by_hand),
        {"state": "Pick a state, such as OH."},
    )
    assert (await edit_listing(client, host, event_id, **picked)).status_code == 422
    assert (await change_address(client, host, event_id, **picked)).status_code == 422

    await next_lookup_in(timedelta(0))
    json_object(await edit_listing(client, staff, event_id, **picked))
    assert (await lan_page(client))["location"] == "Windsor, ON"
    json_object(await edit_listing(client, staff, event_id, **by_hand))
    assert (await as_it_is(client, event_id))["matchedAddress"] is None
    json_object(await change_address(client, staff, event_id, **picked))
    assert (await as_it_is(client, event_id))["matchedAddress"] == WINDSOR_ARENA["display_name"]
    # Its owner can still fix the rest of a Canadian address staff entered.
    await next_lookup_in(timedelta(0))
    json_object(await edit_listing(client, staff, event_id, **by_hand))
    json_object(await edit_listing(client, host, event_id, address="2 Main St", state="ON"))


@pytest.mark.parametrize("was_picked", [True, False], ids=["picked", "by hand"])
async def test_an_owner_moves_a_canadian_lan_only_to_the_united_states(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account, was_picked: bool
):
    fake_nominatim.places[WINDSOR_ARENA_ADDRESS] = [WINDSOR_ARENA]
    event_id, staff = await published(client, host, LISTED_LAN), await create_staff()
    windsor = {"address": "1 Main St", "city": "Windsor", "state": "ON"}
    windsor["timezone"] = "America/Toronto"
    if was_picked:
        reference = await reference_to(
            client, staff, WINDSOR_ARENA_ADDRESS, search=search_address_as_staff
        )
        windsor = {"address": WINDSOR_ARENA_ADDRESS, "reference": reference}
    await next_lookup_in(timedelta(0))
    json_object(await edit_listing(client, staff, event_id, **windsor))
    before = await as_it_is(client, event_id)

    for place in ({"city": "Toronto"}, {"city": "Montreal", "state": "QC"}):
        moved = {"address": "9 King St", "state": "ON", "timezone": "America/Toronto"} | place
        assert_refused_for(
            await edit_listing(client, host, event_id, **moved),
            {"state": "Pick a state, such as OH."},
        )
    assert await as_it_is(client, event_id) == before

    street = {"address": "2 Main St", "city": "Windsor", "state": "ON"}
    json_object(await edit_listing(client, host, event_id, **street, timezone="America/Toronto"))
    assert (await as_it_is(client, event_id))["location"] == "Windsor, ON"
    json_object(await edit_listing(client, host, event_id, **CHICAGO))
    assert (await as_it_is(client, event_id))["location"] == "Chicago, IL"


# ---- while an edit waits -----------------------------------------------------------------


async def test_an_event_cancelled_while_its_address_is_looked_up_isnt_edited(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account
):
    event_id = await published(client, host, LISTED_LAN)
    reference = await reference_to(client, host, CONVENTION_CENTER_ADDRESS)
    await next_lookup_in(timedelta(0))

    async def cancel_it() -> None:
        json_object(await cancel(client, event_id, host))

    fake_nominatim.during_searches = cancel_it

    refused = await edit_listing(client, host, event_id, reference=reference, name="New")

    assert_refused(refused, 409, "This event was cancelled.")
    assert (await as_it_is(client, event_id))["name"] == "Friday Cup"


# ---- what a staff change leaves behind ---------------------------------------------------


async def test_a_staff_edit_is_logged_and_the_owner_told_without_a_name(
    client: httpx.AsyncClient, host: Account
):
    event_id = await published(client, host, LISTED_TOURNAMENT)
    staff = await create_staff(can_manage_money=False)

    json_object(
        await edit_listing(
            client,
            staff,
            event_id,
            name="Saturday Cup",
            startsAt="2030-01-06T03:00:00Z",
            regions=["ALL"],
            feeDetails=["Team: $5", "Late: $10"],
            entryFeeCents=None,
        )
    )

    about = {"event_id": event_id, "event_name": "Saturday Cup"}
    assert await logged_details("event_edit", staff) == {
        **about,
        "old_name": "Friday Cup",
        "new_name": "Saturday Cup",
        "old_starts_at": "2030-01-05T03:00:00Z",
        "new_starts_at": "2030-01-06T03:00:00Z",
        "old_regions": "NA; EU",
        "new_regions": "ALL",
        "old_fee_details": "",
        "new_fee_details": "Team: $5; Late: $10",
        "old_entry_fee_cents": 0,
        "new_entry_fee_cents": None,
    }
    # Renaming it doesn't change where it is.
    page = {"event_path": "/tournaments/friday-cup"}
    assert await told_of_staff(client, host) == [
        about | page | {"summary": "uSync staff edited Saturday Cup."}
    ]


async def test_a_staff_edit_of_an_event_with_no_owner_is_only_logged(client: httpx.AsyncClient):
    staff, event_id = await create_staff(), await staff_posted(client, STAFF_TOURNAMENT)

    json_object(await edit_listing(client, staff, event_id, description="New"))

    details = await logged_details("event_edit", staff)
    assert (details["old_description"], details["new_description"]) == ("", "New")


async def test_an_owners_edit_isnt_logged(client: httpx.AsyncClient, host: Account):
    event_id = await published(client, host, LISTED_LAN)

    json_object(await edit_listing(client, host, event_id, description="New"))

    assert await staff_actions_logged("event_edit") == []
    assert await told_of_staff(client, host) == []


async def test_staff_who_own_the_event_edit_it_as_staff(client: httpx.AsyncClient, host: Account):
    lan = await lan_starting(-10 * DAY, days=2, owner=host)
    await make_staff(host)

    json_object(await edit_listing(client, host, lan.event_id, description="New"))

    assert (await logged_details("event_edit", host))["new_description"] == "New"
    assert await told_of_staff(client, host) == []


async def test_staff_changing_an_owned_listings_image_or_address_is_logged_and_told(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_nominatim: FakeNominatim, host: Account
):
    fake_nominatim.places[NEW_ADDRESS] = [WRIGLEY_FIELD]
    event_id = await published(client, host, LISTED_LAN)
    staff = await create_staff(can_manage_money=False)

    banner = await uploaded_to_event(client, staff, event_id, "banner")
    json_object(await remove_event_image(client, staff, event_id, "banner"))
    reference = await reference_to(client, staff, NEW_ADDRESS)
    json_object(await change_address(client, staff, event_id, NEW_ADDRESS, reference))

    about = {"event_id": event_id, "event_name": "Friday Cup"}
    assert await staff_actions_logged("event_edit") == [
        (staff.email, about | {"old_banner": None, "new_banner": banner}),
        (staff.email, about | {"old_banner": banner, "new_banner": None}),
        (
            staff.email,
            about
            | {
                "old_address": CONVENTION_CENTER_ADDRESS,
                "new_address": NEW_ADDRESS,
                "old_matched_address": "Greater Columbus Convention Center, 400, North High Street,"
                " Columbus, Franklin County, Ohio, 43215, United States",
                "new_matched_address": WRIGLEY_FIELD["display_name"],
                "old_city": "Columbus",
                "new_city": "Chicago",
                "old_state": "OH",
                "new_state": "IL",
                "old_location": "Columbus, OH",
                "new_location": "Chicago, IL",
                "old_starts_at": "2030-01-05T03:00:00Z",
                "new_starts_at": "2030-01-05T04:00:00Z",
                "old_timezone": "America/New_York",
                "new_timezone": "America/Chicago",
            },
        ),
    ]
    page = {"event_path": "/lans/friday-cup"}
    told = about | page | {"summary": "uSync staff edited Friday Cup."}
    assert await told_of_staff(client, host) == [told] * 3


async def test_staff_delaying_a_listed_lan_is_logged_and_its_owner_told(client: httpx.AsyncClient):
    world = await build_world(client, "listed", "open", entered=False)
    staff = await create_staff(can_manage_money=False)

    assert await ACTIONS["delay"].perform(client, world, world.accepted_admin) == ALLOWED
    assert await staff_actions_logged("event_delay") == []
    assert await ACTIONS["delay_once_its_lan_started"].perform(client, world, staff) == ALLOWED

    details = await logged_details("event_delay", staff)
    assert details["event_id"] == world.public_id
    assert details["old_starts_at"] != details["new_starts_at"]
    # Building the bracket was announced before it.
    told = (await told_of_staff(client, world.owner))[0]
    assert told["summary"] == f"uSync staff moved the start of {details['event_name']}."


# ---- finding one and reading it ----------------------------------------------------------


async def find(client: httpx.AsyncClient, name: str) -> list[dict[str, Any]]:
    found = await client.get(
        "/admin/events/search", params={"name": name}, headers=(await create_staff()).headers
    )
    events: list[dict[str, Any]] = json_object(found)["events"]
    return events


async def test_staff_find_any_listed_event_by_part_of_its_name(
    client: httpx.AsyncClient, host: Account
):
    lan = await lan_starting(-10 * DAY, days=2, name="Old Friday LAN", location="Columbus, OH")
    cancelled = await create_lan(name="Friday Off", game="Conventions")
    json_object(await staff_cancel(client, cancelled.event_id, await create_staff()))
    tournament = await published(client, host, LISTED_TOURNAMENT)
    await create_lan(name="Saturday LAN")

    found = await find(client, " friday ")

    assert [(event["name"], event["eventType"], event["stage"]) for event in found] == [
        ("Friday Cup", "tournament", "upcoming"),
        ("Friday Off", "convention", "cancelled"),
        ("Old Friday LAN", "lan", "complete"),
    ]
    assert found[0] == {
        "id": tournament,
        "name": "Friday Cup",
        "eventType": "tournament",
        "game": "Call of Duty",
        "path": "/friday-cup",
        "stage": "upcoming",
        "date": "January 4, 2030",
        "location": None,
        "hasOwner": True,
    }
    assert (found[2]["id"], found[2]["location"], found[2]["hasOwner"]) == (
        str(lan.event_id),
        "Columbus, OH",
        False,
    )


async def test_leagues_are_found_too(client: httpx.AsyncClient):
    league_id = await autumn_league()

    [found] = await find(client, "autumn")

    assert (found["id"], found["eventType"], found["date"]) == (str(league_id), "league", None)


async def test_a_searchs_symbols_are_only_text(client: httpx.AsyncClient):
    await create_lan(name="100% Halo")
    await create_lan(name="1000 Player LAN")

    assert [event["name"] for event in await find(client, "100%")] == ["100% Halo"]
    assert await find(client, "_") == []


@pytest.mark.parametrize("name", ["", "  ", "a\0b", "x" * 81])
async def test_a_search_for_nothing_is_refused(client: httpx.AsyncClient, name: str):
    refused = await client.get(
        "/admin/events/search", params={"name": name}, headers=(await create_staff()).headers
    )

    assert refused.status_code == 422


async def test_staff_read_what_they_can_edit(client: httpx.AsyncClient):
    staff = await create_staff()
    posted = await posted_listing(client, staff, STAFF_LAN | BULLETS | {"verified": True})

    assert await as_it_is(client, posted["id"]) == {
        "id": posted["id"],
        "eventType": "lan",
        "path": "/friday-cup",
        "stage": "upcoming",
        "name": "Friday Cup",
        "description": "",
        "startsAt": "2030-01-05T03:00:00Z",
        "endDate": "2030-01-06",
        "timezone": "America/New_York",
        "game": "halo",
        "teamSize": "4v4",
        "externalUrl": "https://example.gg/friday-cup",
        "entryFeeCents": 0,
        "prizeCents": None,
        "prizeBasis": None,
        **BULLETS,
        "verified": True,
        "seoTitle": None,
        "seoDescription": None,
        "address": CONVENTION_CENTER_ADDRESS,
        "city": "Columbus",
        "state": "OH",
        "location": "Columbus, OH",
        "matchedAddress": "Greater Columbus Convention Center, 400, North High Street, Columbus,"
        " Franklin County, Ohio, 43215, United States",
        "gameTitle": None,
        "gameMode": None,
        "platform": None,
        "bestOf": None,
        "regions": [],
        "skills": [],
        "seasons": [],
        "seasonText": None,
        "startDate": None,
        "region": None,
        "leagueType": None,
        "leagueParent": None,
        "bannerImg": None,
        "headerImg": None,
        "hasOwner": False,
        "hasHost": False,
        "hasStaffBuiltBracket": False,
        "paidPasses": 0,
    }


async def test_staff_read_an_older_tournament(client: httpx.AsyncClient, host: Account):
    event_id = await published(client, host, LISTED_TOURNAMENT)
    await make_older_tournament(event_id, game="halo", skills=["Pro"])

    now = await as_it_is(client, event_id)

    assert (now["game"], now["gameTitle"], now["skills"], now["bestOf"]) == (
        "halo",
        None,
        ["Pro"],
        5,
    )
    assert (now["hasOwner"], now["hasHost"]) == (True, True)
