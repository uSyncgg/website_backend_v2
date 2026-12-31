import uuid

import httpx
import pytest

from app.core import clock
from tests.support.accounts import Account, create_account, create_staff, make_staff
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.event_drafts import (
    LISTED_CONVENTION,
    LISTED_LAN,
    LISTED_TOURNAMENT,
    published,
)
from tests.support.event_images import uploaded_to_event
from tests.support.fake_stripe import FakeStripe
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import add_event_admin, create_event
from tests.support.listed_brackets import create_bracket
from tests.support.listings import autumn_league, create_league_parent
from tests.support.own_listings import own_listing_to_edit
from tests.support.passes import add_tier, buy_pass, create_lan, refund_in_full
from tests.support.responses import assert_refused, json_object
from tests.support.staff_listings import as_it_is, edit_listing
from tests.support.tournaments import make_older_tournament
from tests.support.whole_events import DAY, cancel, lan_starting

# What an owner's edit page starts with. The fields themselves are the ones uSync staff read
# (test_editing_listed_events, test_editing_leagues).

NOT_FOUND = "Event not found."
OVER = "This event is over, so it can't be changed."
CANT_MOVE_START = "This event has started, so only uSync can move its start. Contact uSync support."
ONLY_THE_OWNERS = {"leagueParentName", "betweenSeasons", "cantMoveStartReason"}


@pytest.fixture
async def owner() -> Account:
    return await create_account("host")


async def test_an_owner_reads_their_tournament_as_its_form_would_have_it(
    client: httpx.AsyncClient, owner: Account
):
    event_id = await published(client, owner, LISTED_TOURNAMENT)

    now = json_object(await own_listing_to_edit(client, owner, event_id))

    assert {field: now[field] for field in LISTED_TOURNAMENT if field != "hosting"} == {
        field: value for field, value in LISTED_TOURNAMENT.items() if field != "hosting"
    }
    assert (now["id"], now["path"], now["stage"]) == (event_id, "/friday-cup", "upcoming")
    assert (now["bannerImg"], now["paidPasses"], now["hasStaffBuiltBracket"]) == (None, 0, False)
    assert {field: now[field] for field in ONLY_THE_OWNERS} == {
        "leagueParentName": None,
        "betweenSeasons": False,
        "cantMoveStartReason": None,
    }


@pytest.mark.parametrize("form", [LISTED_TOURNAMENT, LISTED_LAN, LISTED_CONVENTION])
async def test_an_owner_reads_the_same_values_as_staff(
    client: httpx.AsyncClient,
    fake_supabase: FakeSupabase,
    owner: Account,
    form: dict[str, object],
):
    event_id = await published(client, owner, form)
    banner = await uploaded_to_event(client, owner, event_id, "banner")

    now = json_object(await own_listing_to_edit(client, owner, event_id))

    assert now["eventType"] == form["eventType"]
    assert now["bannerImg"] == banner
    assert {field: now[field] for field in now if field not in ONLY_THE_OWNERS} == (
        await as_it_is(client, event_id)
    )


async def test_an_owner_reads_their_league_between_seasons(
    client: httpx.AsyncClient, owner: Account
):
    await create_league_parent(name="Halo Leagues", game="Halo", path="/halo-leagues")
    league = await autumn_league(
        owner=owner,
        group="Halo Leagues",
        seasonality=None,
        seasons=["fall"],
        starts_at=clock.now() - 90 * DAY,
    )

    now = json_object(await own_listing_to_edit(client, owner, league))

    assert (now["eventType"], now["seasons"], now["stage"]) == ("league", ["fall"], "upcoming")
    assert (now["betweenSeasons"], now["leagueParentName"]) == (True, "Halo Leagues")
    assert now["cantMoveStartReason"] is None
    assert {field: now[field] for field in now if field not in ONLY_THE_OWNERS} == (
        await as_it_is(client, league)
    )


async def test_an_older_leagues_season_text_is_there_to_read(
    client: httpx.AsyncClient, owner: Account
):
    league = await autumn_league(owner=owner, seasonality="Fall and Winter")

    now = json_object(await own_listing_to_edit(client, owner, league))

    assert (now["seasonText"], now["seasons"], now["startDate"]) == ("Fall and Winter", [], None)


async def test_older_listings_keep_values_the_form_no_longer_takes(
    client: httpx.AsyncClient, owner: Account
):
    tournament = await listed_tournament(client, owner)
    await make_older_tournament(tournament, game="halo", skills=["Pro"])
    lan = await create_lan(owner=owner, location="The old mill")

    now = json_object(await own_listing_to_edit(client, owner, tournament))
    assert (now["game"], now["gameTitle"], now["skills"]) == ("halo", None, ["Pro"])
    now = json_object(await own_listing_to_edit(client, owner, lan.event_id))
    assert (now["address"], now["location"]) == (None, "The old mill")


async def test_paid_passes_are_counted_and_a_staff_built_bracket_is_told(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, owner: Account
):
    lan = await lan_starting(5 * DAY, owner=owner)
    await add_tier(lan, tier_name="Team", requires_team=True, team_size=2)
    spectator = await add_tier(lan)
    await buy_pass(client, fake_stripe, spectator)
    refunded = await buy_pass(client, fake_stripe, spectator)
    await refund_in_full(client, refunded)
    json_object(
        await create_bracket(
            client,
            await create_staff(),
            lan,
            starts_at=(clock.now() + 5 * DAY).isoformat(),
        ),
        201,
    )

    now = json_object(await own_listing_to_edit(client, owner, lan.event_id))

    assert (now["paidPasses"], now["hasStaffBuiltBracket"]) == (1, True)


async def test_a_started_event_says_why_its_start_cant_move(
    client: httpx.AsyncClient, owner: Account
):
    lan = await lan_starting(-1 * DAY, days=3, owner=owner)

    now = json_object(await own_listing_to_edit(client, owner, lan.event_id))

    assert (now["stage"], now["cantMoveStartReason"]) == ("underway", CANT_MOVE_START)
    assert_refused(
        await edit_listing(client, owner, lan.event_id, startsAt="2030-01-01T12:00:00Z"),
        409,
        CANT_MOVE_START,
    )


async def test_an_event_that_cant_be_edited_says_why(client: httpx.AsyncClient, owner: Account):
    over = await lan_starting(-9 * DAY, owner=owner)
    cancelled = await lan_starting(5 * DAY, owner=owner)
    json_object(await cancel(client, cancelled.event_id, owner))
    converted = await listed_tournament(client, owner)
    json_object(await convert(client, converted, owner, conversion_form(owner)))

    assert_refused(await own_listing_to_edit(client, owner, over.event_id), 409, OVER)
    assert_refused(
        await own_listing_to_edit(client, owner, cancelled.event_id),
        409,
        "This event was cancelled.",
    )
    assert_refused(
        await own_listing_to_edit(client, owner, converted),
        409,
        "uSync hosts this event, so it isn't edited as a listed one.",
    )


async def test_staff_who_own_an_event_read_it_once_its_over_as_they_can_still_edit_it(
    client: httpx.AsyncClient, owner: Account
):
    lan = await lan_starting(-9 * DAY, owner=owner)
    await make_staff(owner)

    now = json_object(await own_listing_to_edit(client, owner, lan.event_id))

    assert (now["stage"], now["cantMoveStartReason"]) == ("complete", None)


async def test_anyone_else_gets_a_not_found(client: httpx.AsyncClient, owner: Account):
    lan = await lan_starting(5 * DAY, owner=owner)
    over = await lan_starting(-9 * DAY, owner=owner)
    unowned = await create_lan()
    hosted = await create_event()
    event_admin = await add_event_admin(client, hosted)
    others = [await create_account(), await create_staff()]

    for other in others:
        for event_id in (lan.event_id, over.event_id, unowned.event_id, uuid.uuid4()):
            assert_refused(await own_listing_to_edit(client, other, event_id), 404, NOT_FOUND)
    assert_refused(await own_listing_to_edit(client, event_admin, hosted.public_id), 404, NOT_FOUND)
    signed_out = await client.get(f"/events/{lan.event_id}/listing")
    assert signed_out.status_code == 401
