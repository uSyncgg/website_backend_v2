import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.models.host_data import Events
from tests.support.accounts import (
    Account,
    add_player_profile,
    create_account,
    create_staff,
    set_verified,
    turn_off_bracket_hosting,
)
from tests.support.converting import (
    conversion_form,
    convert,
    listed_tournament,
    show_images,
    starting_values,
)
from tests.support.event_drafts import LISTED_CONVENTION, LISTED_LAN
from tests.support.event_records import stored_bracket
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    ENTRY_FUNDED,
    FROZEN,
    GUARANTEED,
    HostedEvent,
    admin_invites,
    assert_holds_no_money,
    create_team,
    entered_teams,
    event_page,
    hosted_events,
    register,
    seed_and_publish,
)
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listed_brackets import add_listed_entrant, create_bracket, list_entrants
from tests.support.listings import AUTUMN_LEAGUE_PAGE, autumn_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.money import fund_wallet
from tests.support.notifications import notifications
from tests.support.passes import (
    add_tier,
    buy_pass,
    create_lan,
    deactivate_tier,
    order_pass,
    place_order,
)
from tests.support.responses import assert_refused, assert_refused_for, json_list, json_object
from tests.support.staff_listings import edit_listing
from tests.support.tournaments import make_older_tournament
from tests.support.wallets import WalletBalances, freeze_wallet, wallet_balances
from tests.support.whole_events import DAY, cached_listings_with, cancel, lan_starting

# An event owner converting their listed event to hosted. Who may, and in which stages, is in
# test_event_permissions.py and test_event_stages.py.

HALO_FORM = {"gameTitle": "halo_3", "teamSize": "4v4"}
HAS_PASSES = "LANs with passes on uSync can't be converted to hosted yet."
STAFF_BUILT = (
    "uSync staff built this event's bracket, so it can't be converted to hosted. Contact uSync "
    "support."
)
IN_CANADA = "uSync can't host events in Canada yet, so this one can't be converted to hosted."
NOT_USABLE = "The {} you entered can't be used. Enter it again."


async def hosted_event(
    public_id: str, host: Account, *, entry_fee_cents: int | None = None
) -> HostedEvent:
    """A converted 2v2 tournament, as the hosted event helpers take it."""

    return HostedEvent(
        id=uuid.UUID((await stored_bracket(public_id))["id"]),
        public_id=public_id,
        name="Friday Cup",
        host=host,
        team_size=2,
        entry_fee_cents=entry_fee_cents,
    )


async def test_a_converted_tournament_keeps_what_every_event_has_and_drops_what_was_listed(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")
    event_id = await listed_tournament(
        client,
        host,
        description="Bring a pad.",
        endDate="2030-01-05",
        timezone="America/New_York",
        platform="console_only",
    )
    await show_images(event_id)
    listed = json_object(await client.get(TOURNAMENT_PAGE))
    moderated = fake_openai.moderation_calls
    form = conversion_form(
        host,
        gameTitle="modern_warfare_4",
        gameMode="hardpoint",
        ruleset="codagent_mw4",
        teamSize="4v4",
        bestOf=7,
    )

    converted = json_object(await convert(client, event_id, host, form))

    public_id = converted["bracketPublicId"]
    assert converted == {
        "id": event_id,
        "hosting": "hosted",
        "path": "/friday-cup",
        "bracketPublicId": public_id,
    }
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed | {
        "hosting": "hosted",
        "bracket_public_id": public_id,
        "stage": "registration",
        "url": f"https://www.usync.gg/brackets/{public_id}",
        "game_title": "Modern Warfare 4",
        "game_mode": "Hardpoint",
        "team_size": "4v4",
        "details": ["Bring a pad.", "4v4"],
        "best_of": 7,
        "seo_description": "4v4 Call of Duty tournament, January 4 - 5, 2030. Bring a pad.",
        # Left out of the form, so it's what publishing gives, not what was listed.
        "platform": "pc_allowed",
        "regions": [],
        "skills": [],
    }
    assert fake_openai.moderation_calls == moderated
    assert await notifications(client, host) == {}


async def test_the_form_sets_how_a_converted_event_is_run(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    signup_form = {
        "playerFields": ["Epic ID"],
        "questions": [{"label": "Region", "type": "text", "options": "", "required": True}],
    }
    settings = {
        "format": "double_elim",
        "bestOf": 5,
        "finalBestOf": 7,
        "minEntrants": 4,
        "maxEntrants": 16,
        "restrictions": ["No smurfs"],
        "platform": "console_only",
        "noShowMinutes": 15,
        "signupForm": signup_form,
        "entryFee": "$10 at the door",
        "prize": "A trophy",
    }

    converted = json_object(
        await convert(client, event_id, host, conversion_form(host, **settings))
    )

    page = await event_page(client, converted["bracketPublicId"], host)
    assert {field: page[field] for field in settings} == settings
    assert (page["hostProfile"], page["teamSize"], page["isEventOwner"]) == (
        host.profile_public_id,
        "2v2",
        True,
    )


async def test_teams_find_enter_and_play_a_converted_tournament(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    form = conversion_form(
        host, gameTitle="black_ops_7", gameMode="hardpoint", ruleset="cdl", teamSize="2v2"
    )

    public_id = json_object(await convert(client, event_id, host, form))["bracketPublicId"]

    found = await client.get(
        "/brackets/discover", params={"game": "call_of_duty", "type": "tournament"}
    )
    assert [event["id"] for event in json_object(found)["events"]] == [public_id]
    assert [event["id"] for event in await hosted_events(client, host)] == [public_id]
    event = await hosted_event(public_id, host)
    for _ in range(2):
        entered = json_object(await register(client, event, await create_team()))
    seeds = [entrant["id"] for entrant in entered["entrants"]]
    _, published = await seed_and_publish(client, event, seeds, host)
    assert (published["stage"], list(published["bracket"]["matches"])) == ("live", ["r0m0"])


# ---- LANs ------------------------------------------------------------------------------


async def test_a_converted_lan_keeps_its_place_dates_and_page(client: httpx.AsyncClient):
    host = await create_account("host")
    await set_verified(host)
    lan = await create_lan(
        name="Friday Cup",
        path="/friday-cup",
        host=host,
        first_day=date(2030, 1, 4),
        last_day=date(2030, 1, 6),
        start_time=time(22),
        location="Honolulu, HI",
        timezone="Pacific/Honolulu",
        lat=21.3,
        long=-157.9,
        description="Bring a pad.",
        details=["Written by uSync."],
        team_size=2,
        header_img="header.webp",
        banner_img="banner.webp",
        seo_title="Friday Cup LAN",
        seo_description="A Halo LAN in Honolulu.",
    )
    listed = json_object(await client.get(LAN_PAGE))
    assert await cached_listings_with(client, lan) == {"game", "type", "sitemap"}

    converted = json_object(
        await convert(client, lan.event_id, host, conversion_form(host, **HALO_FORM))
    )

    public_id = converted["bracketPublicId"]
    assert converted == {
        "id": str(lan.event_id),
        "hosting": "hosted",
        "path": "/friday-cup",
        "bracketPublicId": public_id,
    }
    page = json_object(await client.get(LAN_PAGE))
    assert page == listed | {
        "hosting": "hosted",
        "bracket_public_id": public_id,
        "stage": "registration",
        "url": f"https://www.usync.gg/brackets/{public_id}",
        "details": ["Bring a pad.", "4v4"],
        "fee_details": ["Free entry"],
        "team_size": "4v4",
        "entry_fee_cents": 0,
    }
    assert (page["date"], page["lat"], page["long"]) == ("January 4 - 6, 2030", 21.3, -157.9)
    bracket_page = await event_page(client, public_id)
    assert (bracket_page["venue"], bracket_page["description"]) == ("Honolulu, HI", "Bring a pad.")
    assert await cached_listings_with(client, lan) == {"sitemap"}
    assert json_list(await client.get("/events/lans/Halo")) == []


async def test_a_claimed_listing_converts_with_its_details_as_the_description(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    lan = await create_lan(
        path="/friday-cup",
        owner=owner,
        details=["Bring a pad.", "Doors open at 9."],
        fee_details=["$100 per team"],
    )

    converted = json_object(
        await convert(client, lan.event_id, owner, conversion_form(owner, **HALO_FORM))
    )

    page = await event_page(client, converted["bracketPublicId"], owner)
    assert (page["description"], page["hostProfile"], page["teamSize"]) == (
        "Bring a pad.\nDoors open at 9.",
        owner.profile_public_id,
        "4v4",
    )
    assert json_object(await client.get(LAN_PAGE))["fee_details"] == ["Free entry"]


async def test_a_converted_lan_cant_be_delayed_past_its_last_day(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner, first_day=date(2030, 1, 4), last_day=date(2030, 1, 6))
    public_id = json_object(
        await convert(client, lan.event_id, owner, conversion_form(owner, **HALO_FORM))
    )["bracketPublicId"]

    # The evening of the 6th at the venue, then the 7th.
    on_the_last_day, after_it = "2030-01-07T03:00:00Z", "2030-01-07T17:00:00Z"
    delayed = await delay(client, public_id, owner, on_the_last_day)
    refused = await delay(client, public_id, owner, after_it)

    json_object(delayed)
    assert_refused(
        refused, 422, "This event ends on January 6, 2030, so it can't start after that."
    )
    page = await event_page(client, public_id, owner)
    assert datetime.fromisoformat(page["startsAt"]) == datetime(2030, 1, 7, 3, tzinfo=UTC)


async def delay(
    client: httpx.AsyncClient, public_id: str, account: Account, starts_at: str
) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/delays", json={"startsAt": starts_at}, headers=account.headers
    )


# ---- money and admins ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("settings", "fee_and_prize"),
    [
        (ENTRY_FUNDED, (500, None, "entrant_based")),
        (GUARANTEED, (0, 10_000, "guaranteed")),
        ({}, (0, None, None)),
    ],
    ids=["entry fee inside the limits", "another prize", "neither"],
)
async def test_a_converted_event_charges_and_pays_what_the_form_says_not_the_listing(
    client: httpx.AsyncClient,
    settings: dict[str, Any],
    fee_and_prize: tuple[int, int | None, str | None],
):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=10_000)
    # More than a hosted event may charge.
    event_id = await listed_tournament(
        client, host, entryFeeCents=60_000, prizeCents=100_000, prizeBasis="guaranteed"
    )

    json_object(await convert(client, event_id, host, conversion_form(host, **settings)))

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["entry_fee_cents"], page["prize_cents"], page["prize_basis"]) == fee_and_prize


async def test_picked_admins_are_invited_only_once_the_event_has_converted(
    client: httpx.AsyncClient,
):
    host, admin = await create_account("host"), await create_account()
    event_id = await listed_tournament(client, host)
    # Picked twice, but invited once.
    form = conversion_form(host, admins=[admin.profile_public_id] * 2)

    assert (await convert(client, event_id, host, form | {"bestOf": 2})).status_code == 422
    assert await admin_invites(client, admin) == []
    json_object(await convert(client, event_id, host, form))

    [invite] = await admin_invites(client, admin)
    assert invite["eventName"] == "Friday Cup"


@pytest.mark.parametrize(
    ("deposited_cents", "frozen", "reason"),
    [
        (
            9_999,
            False,
            (
                "Sign-ups open once your $100.00 guaranteed prize is paid in, and your wallet "
                "doesn't have enough. Add funds, then convert the event."
            ),
        ),
        (10_000, True, FROZEN),
    ],
    ids=["short", "frozen"],
)
async def test_a_wallet_that_cant_pay_the_guarantee_leaves_the_event_listed(
    client: httpx.AsyncClient, deposited_cents: int, frozen: bool, reason: str
):
    host, admin = await create_account("host"), await create_account()
    await fund_wallet(host, deposited_cents=deposited_cents)
    if frozen:
        await freeze_wallet(host)
    event_id = await listed_tournament(
        client, host, entryFeeCents=500, prizeCents=100_000, prizeBasis="guaranteed"
    )
    listed = json_object(await client.get(TOURNAMENT_PAGE))
    form = conversion_form(host, admins=[admin.profile_public_id], **GUARANTEED)

    refused = await convert(client, event_id, host, form)

    assert_refused(refused, 409, reason)
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed
    assert await hosted_events(client, host) == []
    assert await wallet_balances(client, host) == WalletBalances(deposited=deposited_cents)
    assert await admin_invites(client, admin) == []


async def test_a_host_who_adds_the_missing_funds_can_convert(client: httpx.AsyncClient):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=9_999)
    event_id = await listed_tournament(client, host)
    form = conversion_form(host, **GUARANTEED)
    assert (await convert(client, event_id, host, form)).status_code == 409

    await fund_wallet(host, deposited_cents=1)

    json_object(await convert(client, event_id, host, form))
    assert await wallet_balances(client, host) == WalletBalances()


async def test_a_team_pays_to_enter_a_converted_event_and_cancelling_refunds_everyone(
    client: httpx.AsyncClient,
):
    host, team = await create_account("host"), await create_team()
    await fund_wallet(host, deposited_cents=10_000)
    await fund_wallet(team.captain, deposited_cents=2_500)
    event_id = await listed_tournament(
        client,
        host,
        entryFeeCents=700,
        prizeCents=100_000,
        prizeBasis="guaranteed",
    )
    form = conversion_form(
        host,
        gameTitle="black_ops_7",
        gameMode="hardpoint",
        ruleset="cdl",
        entryFeeCents=1_250,
        **GUARANTEED,
    )

    public_id = json_object(await convert(client, event_id, host, form))["bracketPublicId"]
    event = await hosted_event(public_id, host, entry_fee_cents=1_250)
    json_object(await register(client, event, team, "team"))

    assert await entered_teams(client, event) == [team.public_id]
    assert await wallet_balances(client, team.captain) == WalletBalances()
    assert await wallet_balances(client, host) == WalletBalances()

    json_object(await cancel(client, event_id, host))

    assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2_500)
    assert await wallet_balances(client, host) == WalletBalances(deposited=10_000)
    await assert_holds_no_money(event)


async def test_a_lan_converts_with_a_different_entry_fee_and_prize(client: httpx.AsyncClient):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=15_000)
    lan_id = await listed_tournament(
        client,
        host,
        **LISTED_LAN
        | {"entryFeeCents": 60_000, "prizeCents": 100_000, "prizeBasis": "entrant_based"},
    )
    form = conversion_form(host, **HALO_FORM, **GUARANTEED, entryFeeCents=500)

    json_object(await convert(client, lan_id, host, form))

    assert json_object(await client.get(LAN_PAGE))["fee_details"] == [
        "$5.00 per player",
        "$100.00 prize pool, guaranteed",
    ]
    assert await wallet_balances(client, host) == WalletBalances(deposited=5_000)


# ---- what can't convert ----------------------------------------------------------------


async def test_a_convention_cant_convert(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host, **LISTED_CONVENTION)
    listed = json_object(await client.get(LAN_PAGE))

    # Before anything about the form, so the host doesn't fix it for nothing.
    refused = await convert(client, event_id, host, {})

    assert_refused(
        refused, 409, "uSync can't host a convention, so it can't be converted to hosted."
    )
    assert json_object(await client.get(LAN_PAGE)) == listed
    assert await hosted_events(client, host) == []


@pytest.mark.parametrize("looked_up", [True, False], ids=["looked up", "older free text"])
async def test_a_canadian_lan_cant_convert(client: httpx.AsyncClient, looked_up: bool):
    owner = await create_account("host")
    lan = await create_lan(path="/friday-cup", owner=owner, location="Windsor, ON")
    if looked_up:
        place = {"address": "1 Main St", "city": "Windsor", "state": "ON"}
        staff = await create_staff()
        json_object(
            await edit_listing(client, staff, lan.event_id, **place, timezone="America/Toronto")
        )
    listed = json_object(await client.get(LAN_PAGE))

    for refused in (
        await starting_values(client, lan.event_id, owner),
        await convert(client, lan.event_id, owner, conversion_form(owner, **HALO_FORM)),
    ):
        assert_refused(refused, 409, IN_CANADA)

    assert json_object(await client.get(LAN_PAGE)) == listed
    assert await hosted_events(client, owner) == []


async def test_an_older_tournament_for_another_game_cant_convert(client: httpx.AsyncClient):
    owner = await create_account("host")
    event_id = await listed_tournament(client, owner)
    await make_older_tournament(event_id, game="halo", skills=["Pro"])
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    for refused in (
        await starting_values(client, event_id, owner),
        await convert(client, event_id, owner, conversion_form(owner, **HALO_FORM)),
    ):
        assert_refused(
            refused,
            409,
            "uSync can only host Call of Duty tournaments for now, so this one can't be converted "
            "to hosted.",
        )

    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed
    assert await hosted_events(client, owner) == []


@pytest.mark.parametrize("sold", ["nothing", "an unpaid pass", "a paid pass"])
async def test_a_lan_with_passes_stays_listed_even_once_theyre_off_sale(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, sold: str
):
    owner = await create_account("host")
    lan = await create_lan(path="/friday-cup", owner=owner)
    lan_pass = await add_tier(lan)
    if sold == "an unpaid pass":
        await place_order(client, lan_pass)
    elif sold == "a paid pass":
        await buy_pass(client, fake_stripe, lan_pass)
    await deactivate_tier(lan_pass)
    listed = json_object(await client.get(LAN_PAGE))

    refused = await convert(client, lan.event_id, owner, {})

    assert_refused(refused, 409, HAS_PASSES)
    assert json_object(await client.get(LAN_PAGE)) == listed
    assert await hosted_events(client, owner) == []


async def test_a_lan_with_a_staff_built_bracket_stays_listed(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await create_lan(path="/friday-cup", owner=owner)
    await add_tier(lan, requires_team=True, team_size=2)
    public_id = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    await add_listed_entrant(client, staff, lan, "Team 1")
    listed = json_object(await client.get(LAN_PAGE))
    bracket = await event_page(client, public_id, staff)
    entrants = json_object(await list_entrants(client, staff, lan))

    refused = await convert(client, lan.event_id, owner, {})

    assert_refused(refused, 409, STAFF_BUILT)
    assert json_object(await client.get(LAN_PAGE)) == listed
    assert await event_page(client, public_id, staff) == bracket
    assert json_object(await list_entrants(client, staff, lan)) == entrants


async def test_a_league_cant_convert(client: httpx.AsyncClient):
    owner = await create_account("host")
    league_id = await autumn_league(owner=owner)
    listed = json_object(await client.get(AUTUMN_LEAGUE_PAGE))

    refused = await convert(client, league_id, owner, conversion_form(owner))

    assert_refused(refused, 409, "Leagues can't be converted to hosted yet.")
    assert json_object(await client.get(AUTUMN_LEAGUE_PAGE)) == listed


@pytest.mark.parametrize("why", ["underway", "complete", "cancelled", "another account", "staff"])
async def test_an_event_refused_for_who_or_when_reads_as_it_did(
    client: httpx.AsyncClient, why: str
):
    owner = await create_account("host")
    match why:
        case "underway":
            lan = await lan_starting(-DAY, days=5, path="/friday-cup", host=owner)
        case "complete":
            lan = await lan_starting(-5 * DAY, path="/friday-cup", host=owner)
        case _:
            lan = await create_lan(path="/friday-cup", host=owner)
    if why == "cancelled":
        json_object(await cancel(client, lan.event_id, owner))
    actor = owner
    if why == "another account":
        actor = await create_account("host")
    elif why == "staff":
        actor = await create_staff(can_manage_money=True)
    listed = json_object(await client.get(LAN_PAGE))

    refused = await convert(client, lan.event_id, actor, conversion_form(owner, **HALO_FORM))

    assert refused.status_code == (404 if why in ("another account", "staff") else 409)
    assert json_object(await client.get(LAN_PAGE)) == listed
    assert await hosted_events(client, owner) == []


# ---- what's wrong with the form --------------------------------------------------------


@pytest.mark.parametrize(
    ("game", "form", "problems"),
    [
        (
            {"gameMode": "hardpoint"},
            {},
            {
                "hostProfile": "Pick a host profile to convert this event with.",
                "teamSize": "Pick a team size.",
                "format": "Pick one of the bracket formats offered.",
                "bestOf": "Pick a best of.",
                "gameTitle": "Pick which Call of Duty game.",
                "gameMode": "Pick a game mode this game offers.",
                "ruleset": "Pick one of the rulesets offered for this game.",
            },
        ),
        (
            {},
            {
                "teamSize": "4v3",
                "format": "ladder",
                "bestOf": 2,
                "finalBestOf": 4,
                "minEntrants": 16,
                "maxEntrants": 8,
                "gameTitle": "halo_3",
                "ruleset": "cdl",
            },
            {
                "hostProfile": "Pick a host profile to convert this event with.",
                "teamSize": "Both sides need the same team size.",
                "format": "Pick one of the bracket formats offered.",
                "bestOf": "Best of has to be odd.",
                "finalBestOf": "Finals need an odd best of.",
                "minEntrants": "The minimum can't be more than the maximum.",
                "gameTitle": "Pick which Call of Duty game.",
                "gameMode": "Pick a game mode this game offers.",
            },
        ),
    ],
    ids=["empty, though the listing has a title and mode", "wrong"],
)
async def test_every_problem_with_the_form_is_reported_at_once(
    client: httpx.AsyncClient,
    game: dict[str, Any],
    form: dict[str, Any],
    problems: dict[str, str],
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host, **game)
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    refused = await convert(client, event_id, host, form)

    assert_refused_for(refused, problems)
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed
    assert await hosted_events(client, host) == []


@pytest.mark.parametrize(
    ("field", "value", "label"),
    [
        ("teamSize", "eleven", "team size"),
        ("maxEntrants", 5_000, "max entrants"),
        ("guaranteeCents", 0, "guarantee cents"),
        ("payoutStructure", [], "payout structure"),
        ("noShowMinutes", "soon", "no show minutes"),
        ("signupForm", {"questions": [{"label": ""}, {"type": "number"}]}, "signup form"),
        ("format", "single\0elim", "format"),
    ],
)
async def test_a_value_no_hosted_event_could_have_is_a_problem_with_its_field(
    client: httpx.AsyncClient, field: str, value: object, label: str
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    form = conversion_form(host, finalBestOf=2, **GUARANTEED) | {field: value}

    refused = await convert(client, event_id, host, form)

    assert_refused_for(
        refused, {field: NOT_USABLE.format(label), "finalBestOf": "Finals need an odd best of."}
    )
    assert json_object(await client.get(TOURNAMENT_PAGE))["hosting"] == "listed"


async def test_a_value_out_of_range_is_reported_with_everything_missing(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    refused = await convert(client, event_id, host, {"bestOf": 99})

    assert_refused_for(
        refused,
        {
            "hostProfile": "Pick a host profile to convert this event with.",
            "teamSize": "Pick a team size.",
            "format": "Pick one of the bracket formats offered.",
            "bestOf": NOT_USABLE.format("best of"),
            "gameTitle": "Pick which Call of Duty game.",
            "gameMode": "Pick a game mode this game offers.",
            "ruleset": "Pick one of the rulesets offered for this game.",
        },
    )


async def test_values_out_of_range_wait_until_the_event_can_convert_and_the_host_is_theirs(
    client: httpx.AsyncClient,
):
    host, other = await create_account("host"), await create_account("host")
    event_id = await listed_tournament(client, host)
    lan = await create_lan(owner=host, game="Conventions")

    hidden = await convert(client, event_id, other, {"bestOf": 99})
    convention = await convert(client, lan.event_id, host, {"bestOf": 99})
    not_theirs = await convert(client, event_id, host, conversion_form(other, bestOf=99))

    assert (hidden.status_code, convention.status_code, not_theirs.status_code) == (404, 409, 403)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Saturday Cup"),
        ("description", "Bring a pad."),
        ("startsAt", "2030-02-01T18:00:00Z"),
        ("game", "halo"),
        ("eventType", "tournament"),
        # What only a listing has.
        ("prizeCents", 100_000),
        ("payments", {"enabled": True}),
        ("signupForm", {"playerFeilds": []}),
    ],
)
async def test_a_field_the_form_doesnt_have_is_refused(
    client: httpx.AsyncClient, field: str, value: object
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    refused = json_object(
        await convert(client, event_id, host, conversion_form(host, **{field: value})), 422
    )

    [problem] = refused["detail"]
    assert (problem["type"], problem["loc"][:2]) == ("extra_forbidden", ["body", field])
    assert json_object(await client.get(TOURNAMENT_PAGE))["hosting"] == "listed"


@pytest.mark.parametrize("whose", ["another host's", "a player profile"])
async def test_the_host_must_be_one_of_the_owners_host_profiles(
    client: httpx.AsyncClient, whose: str
):
    host = await create_account("host")
    profile = (
        await create_account("host")
        if whose == "another host's"
        else await add_player_profile(host)
    )
    event_id = await listed_tournament(client, host)
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    refused = await convert(client, event_id, host, conversion_form(profile))

    assert_refused(refused, 403, "Convert events with a host profile.")
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed


async def test_a_host_with_bracket_hosting_off_cant_convert(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    listed = json_object(await client.get(TOURNAMENT_PAGE))
    await turn_off_bracket_hosting(host)

    refused = await convert(client, event_id, host, conversion_form(host))

    assert_refused(refused, 403, "Bracket hosting is turned off for this profile.")
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed


async def test_money_and_admin_problems_are_reported_with_the_rest(client: httpx.AsyncClient):
    host, fine = await create_account("host"), await create_account()
    own_player, other_host = await add_player_profile(host), await create_account("host")
    picks = [profile.profile_public_id for profile in (own_player, fine, other_host)] + ["nobody"]
    event_id = await listed_tournament(client, host, entryFeeCents=60_000)
    # The listing's own fee, with a payout that doesn't add up.
    money = {"prizeFunding": "entry_funded", "entryFeeCents": 60_000, "payoutStructure": [9_000]}

    refused = await convert(
        client, event_id, host, conversion_form(host, bestOf=2, admins=picks, **money)
    )

    assert_refused_for(
        refused,
        {
            "bestOf": "Best of has to be odd.",
            "entryFeeCents": "Entry fees are $1.00 to $500.00 per player.",
            "payoutStructure": "The payout percentages have to add up to 100%.",
            f"admins.{own_player.profile_public_id}": "You already run this event.",
            f"admins.{other_host.profile_public_id}": "Player not found.",
            "admins.nobody": "Player not found.",
        },
    )
    assert await hosted_events(client, host) == []
    assert await admin_invites(client, fine) == []


async def test_a_form_takes_up_to_10_admins(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    picks = [(await create_account()).profile_public_id for _ in range(11)]

    refused = await convert(client, event_id, host, conversion_form(host, admins=picks))

    assert_refused_for(refused, {"admins": NOT_USABLE.format("admins")})
    json_object(await convert(client, event_id, host, conversion_form(host, admins=picks[:10])))


# ---- at the same time ------------------------------------------------------------------


async def test_converting_twice_at_once_makes_one_hosted_event(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    tabs = await asyncio.gather(
        *(convert(client, event_id, host, conversion_form(host)) for _ in range(2))
    )

    first, second = sorted(tabs, key=lambda tab: tab.status_code)
    public_id = json_object(first)["bracketPublicId"]
    assert_refused(second, 409, "This event is already hosted on uSync.")
    assert [event["id"] for event in await hosted_events(client, host)] == [public_id]


async def test_converting_twice_at_once_takes_one_guarantee(client: httpx.AsyncClient):
    host = await create_account("host")
    # Enough for both.
    await fund_wallet(host, deposited_cents=25_000)
    event_id = await listed_tournament(client, host)
    form = conversion_form(host, **GUARANTEED)

    tabs = await asyncio.gather(*(convert(client, event_id, host, form) for _ in range(2)))

    assert sorted(tab.status_code for tab in tabs) == [200, 409]
    assert await wallet_balances(client, host) == WalletBalances(deposited=15_000)


async def test_an_event_cancelled_as_its_owner_converts_it_is_never_half_converted(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    first_to_cancel = await listed_tournament(client, host, name="Cancelled First")
    first_to_convert = await listed_tournament(client, host, name="Converted First")

    async def converting(event_id: str) -> httpx.Response:
        return await convert(client, event_id, host, conversion_form(host))

    async def cancelling(event_id: str) -> httpx.Response:
        return await cancel(client, event_id, host)

    cancelled, refused = await in_turn(first_to_cancel, cancelling, converting)
    converted, cancelled_after = await in_turn(first_to_convert, converting, cancelling)

    json_object(cancelled)
    assert_refused(
        refused,
        409,
        "This event was cancelled, so it can't be converted to hosted. Post a new event instead.",
    )
    page = json_object(await client.get("/events/tournaments/cancelled-first/information"))
    assert (page["hosting"], page["stage"]) == ("listed", "cancelled")
    public_id = json_object(converted)["bracketPublicId"]
    assert json_object(cancelled_after)["id"] == public_id
    page = json_object(await client.get("/events/tournaments/converted-first/information"))
    assert (page["hosting"], page["stage"]) == ("hosted", "cancelled")


@pytest.mark.parametrize("first", ["order", "convert"])
async def test_a_pass_ordered_as_its_lan_is_converted_keeps_it_listed(
    client: httpx.AsyncClient, first: str
):
    owner = await create_account("host")
    lan = await create_lan(path="/friday-cup", owner=owner)
    lan_pass = await add_tier(lan)

    async def converting(event_id: str) -> httpx.Response:
        return await convert(client, event_id, owner, conversion_form(owner, **HALO_FORM))

    async def ordering(event_id: str) -> httpx.Response:
        return await order_pass(client, lan_pass)

    if first == "order":
        ordered, refused = await in_turn(str(lan.event_id), ordering, converting)
    else:
        refused, ordered = await in_turn(str(lan.event_id), converting, ordering)

    json_object(ordered)
    assert_refused(refused, 409, HAS_PASSES)
    assert json_object(await client.get(LAN_PAGE))["hosting"] == "listed"


async def in_turn(
    event_id: str,
    first: Callable[[str], Awaitable[httpx.Response]],
    second: Callable[[str], Awaitable[httpx.Response]],
) -> list[httpx.Response]:
    """Both requests at the same time, with the first one getting the event first."""

    async with rows_held(select(Events).where(Events.id == event_id)):
        ahead = asyncio.ensure_future(first(event_id))
        await requests_waiting(1)
        behind = asyncio.ensure_future(second(event_id))
        await requests_waiting(2)
    return list(await asyncio.gather(ahead, behind))
