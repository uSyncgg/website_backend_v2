from collections.abc import Awaitable, Callable
from typing import Literal, NamedTuple

import httpx
import pytest

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff, make_staff
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.fake_stripe import FakeStripe
from tests.support.listed_brackets import create_bracket
from tests.support.listings import autumn_league
from tests.support.own_listings import own_listed
from tests.support.passes import (
    Lan,
    add_tier,
    buy_pass,
    create_lan,
    order_with_status,
    place_order,
    refund_in_full,
)
from tests.support.responses import json_object
from tests.support.staff_listings import edit_listing
from tests.support.tournaments import make_older_tournament
from tests.support.whole_events import DAY, cancel, delete, lan_starting

# What the owner's list of listed events says each one allows, checked against what the action then
# does. Which refusal each action gives is in test_event_stages.py and the actions' own tests.

EventKind = Literal["lan", "convention", "tournament", "league"]
Action = Literal["canEdit", "canConvert", "canCancel", "canDelete"]
ACTIONS: tuple[Action, ...] = ("canEdit", "canConvert", "canCancel", "canDelete")

HAS_PASSES = "LANs with passes on uSync can't be converted to hosted yet."
STAFF_BUILT = (
    "uSync staff built this event's bracket, so it can't be converted to hosted. Contact uSync "
    "support."
)


class When(NamedTuple):
    """An event's dates as days from now, and when it was cancelled."""

    first_day: int
    last_day: int
    cancelled: int | None = None


WORLDS: dict[str, When] = {
    "upcoming": When(5, 7),
    "underway": When(-2, 2),
    "complete": When(-9, -7),
    "cancelled before it started": When(5, 7, cancelled=0),
    "cancelled once underway": When(-2, 2, cancelled=0),
    "cancelled, then its start passed": When(-2, 2, cancelled=-5),
}
ALLOWED: dict[str, set[Action]] = {
    "upcoming": {"canEdit", "canConvert", "canCancel"},
    "underway": {"canEdit"},
    "complete": set(),
    "cancelled before it started": {"canDelete"},
    "cancelled once underway": set(),
    "cancelled, then its start passed": {"canDelete"},
}
CONVERTIBLE: set[EventKind] = {"lan", "tournament"}


async def post_event(client: httpx.AsyncClient, kind: EventKind, owner: Account) -> object:
    match kind:
        case "lan":
            return (await create_lan(owner=owner)).event_id
        case "convention":
            return (await create_lan(owner=owner, game="Conventions")).event_id
        case "tournament":
            return await listed_tournament(client, owner, timezone="UTC")
        case "league":
            # Without a season, so it completes.
            return await autumn_league(owner=owner, seasonality=None)


async def move(event_id: object, when: When) -> None:
    now = clock.now()
    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, event_id)
        event.starts_at = now + when.first_day * DAY
        event.end_date = (now + when.last_day * DAY).date()
        event.timezone = "UTC"
        if when.cancelled is not None:
            event.cancelled_at = now + when.cancelled * DAY


async def edit(client: httpx.AsyncClient, event_id: object, owner: Account) -> httpx.Response:
    return await edit_listing(client, owner, event_id, name="Renamed")


async def convert_it(client: httpx.AsyncClient, event_id: object, owner: Account) -> httpx.Response:
    [event] = await own_listed(client, owner)
    halo = {"gameTitle": "halo_3", "teamSize": "4v4"} if event["game"] == "Halo" else {}
    return await convert(client, event_id, owner, conversion_form(owner, **halo))


PERFORM: dict[Action, Callable[[httpx.AsyncClient, object, Account], Awaitable[httpx.Response]]] = {
    "canEdit": edit,
    "canConvert": convert_it,
    "canCancel": cancel,
    "canDelete": delete,
}


async def assert_answer_is_true(
    client: httpx.AsyncClient, owner: Account, event_id: object, action: Action
) -> None:
    """Does the action, which changes the owner's list only if the list said it's allowed."""

    before = await own_listed(client, owner)
    answer = before[0][action]

    done = await PERFORM[action](client, event_id, owner)

    assert ((await own_listed(client, owner)) != before) is answer, done.text
    # Cancelling a cancelled event again is accepted, but there's nothing left to offer.
    if not answer and not (action == "canCancel" and before[0]["stage"] == "cancelled"):
        assert done.status_code == 409, done.text


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("world", WORLDS)
@pytest.mark.parametrize("kind", ["lan", "convention", "tournament", "league"])
async def test_each_answer_is_what_the_action_then_does(
    client: httpx.AsyncClient, kind: EventKind, world: str, action: Action
):
    owner = await create_account("host")
    event_id = await post_event(client, kind, owner)
    await move(event_id, WORLDS[world])
    [event] = await own_listed(client, owner)
    expected = action in ALLOWED[world] and (action != "canConvert" or kind in CONVERTIBLE)

    assert event[action] is expected
    assert event["cantConvertReason"] is None
    await assert_answer_is_true(client, owner, event_id, action)


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_seasonal_league_between_seasons_is_upcoming_again(
    client: httpx.AsyncClient, action: Action
):
    owner = await create_account("host")
    league = await autumn_league(
        owner=owner, seasonality=None, seasons=["fall"], starts_at=clock.now() - 90 * DAY
    )
    [event] = await own_listed(client, owner)

    assert {name for name in ACTIONS if event[name]} == {"canEdit", "canCancel"}
    await assert_answer_is_true(client, owner, league, action)


# ---- converting ------------------------------------------------------------------------


async def with_passes(client: httpx.AsyncClient, lan: Lan) -> None:
    await add_tier(lan, is_active=False)


async def with_a_bracket(client: httpx.AsyncClient, lan: Lan) -> None:
    await add_tier(lan, requires_team=True, team_size=2)
    starts_at = (clock.now() + 2 * DAY).isoformat()
    json_object(await create_bracket(client, await create_staff(), lan, starts_at=starts_at), 201)


@pytest.mark.parametrize(
    ("build", "reason"),
    [(with_passes, HAS_PASSES), (with_a_bracket, STAFF_BUILT)],
    ids=["passes", "a staff-built bracket"],
)
async def test_a_lan_that_cant_convert_says_why_until_it_starts(
    client: httpx.AsyncClient,
    build: Callable[[httpx.AsyncClient, Lan], Awaitable[None]],
    reason: str,
):
    owner = await create_account("host")
    lan = await lan_starting(2 * DAY, owner=owner, days=3)
    await build(client, lan)

    [event] = await own_listed(client, owner)

    assert (event["canConvert"], event["cantConvertReason"]) == (False, reason)
    refused = await convert_it(client, lan.event_id, owner)
    assert (refused.status_code, refused.json()["detail"]) == (409, reason)

    await move(lan.event_id, WORLDS["underway"])
    [event] = await own_listed(client, owner)
    assert (event["canConvert"], event["cantConvertReason"]) == (False, None)


async def test_a_canadian_lan_doesnt_offer_to_convert(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner, location="Toronto, ON", timezone="America/Toronto")

    [event] = await own_listed(client, owner)

    assert (event["canConvert"], event["cantConvertReason"]) == (False, None)
    await assert_answer_is_true(client, owner, lan.event_id, "canConvert")


async def test_an_older_tournament_for_another_game_doesnt_offer_to_convert(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    event_id = await listed_tournament(client, owner)
    await make_older_tournament(event_id, game="halo", skills=["Pro"])

    [event] = await own_listed(client, owner)

    assert (event["canConvert"], event["cantConvertReason"]) == (False, None)
    await assert_answer_is_true(client, owner, event_id, "canConvert")


# ---- passes and staff-built brackets ---------------------------------------------------


async def test_paid_passes_are_counted_and_keep_a_cancelled_lan_from_being_deleted(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner = await create_account("host")
    lan = await lan_starting(2 * DAY, owner=owner)
    lan_pass = await add_tier(lan)
    for _ in range(2):
        order = await buy_pass(client, fake_stripe, lan_pass)
    await order_with_status(client, fake_stripe, lan_pass, "expired")
    [event] = await own_listed(client, owner)
    assert (event["paidPasses"], event["canCancel"]) == (2, True)

    json_object(await cancel(client, lan.event_id, owner))
    await refund_in_full(client, order)

    [event] = await own_listed(client, owner)
    assert (event["paidPasses"], event["canDelete"]) == (1, False)
    await assert_answer_is_true(client, owner, lan.event_id, "canDelete")


async def test_a_cancelled_lan_can_be_deleted_once_its_unpaid_orders_are_released(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    lan = await lan_starting(2 * DAY, owner=owner)
    await place_order(client, await add_tier(lan))
    # Not through the API, which releases the order.
    await move(lan.event_id, WORLDS["cancelled before it started"])

    [event] = await own_listed(client, owner)

    assert (event["paidPasses"], event["canDelete"]) == (0, False)
    await assert_answer_is_true(client, owner, lan.event_id, "canDelete")


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_staff_built_bracket_doesnt_keep_its_lan_from_being_deleted(
    client: httpx.AsyncClient, action: Action
):
    owner = await create_account("host")
    lan = await lan_starting(2 * DAY, owner=owner, days=3)
    await with_a_bracket(client, lan)
    json_object(await cancel(client, lan.event_id, owner))

    [event] = await own_listed(client, owner)

    assert {name for name in ACTIONS if event[name]} == {"canDelete"}
    await assert_answer_is_true(client, owner, lan.event_id, action)


@pytest.mark.parametrize("action", ACTIONS)
async def test_staff_who_own_an_event_are_told_what_staff_may_do(
    client: httpx.AsyncClient, action: Action
):
    owner = await create_account("host")
    lan = await create_lan(owner=owner)
    await move(lan.event_id, WORLDS["complete"])
    await make_staff(owner)

    [event] = await own_listed(client, owner)

    assert {name for name in ACTIONS if event[name]} == {"canEdit", "canDelete"}
    await assert_answer_is_true(client, owner, lan.event_id, action)


async def test_each_event_of_a_page_has_its_own_answers(client: httpx.AsyncClient):
    owner = await create_account("host")
    await lan_starting(9 * DAY, owner=owner, name="Plain")
    sells = await lan_starting(8 * DAY, owner=owner, name="Sells passes")
    await with_passes(client, sells)
    built = await lan_starting(DAY, owner=owner, name="Has a bracket", days=3)
    await with_a_bracket(client, built)
    called_off = await lan_starting(7 * DAY, owner=owner, name="Called off")
    json_object(await cancel(client, called_off.event_id, owner))

    events = await own_listed(client, owner)

    assert [
        (event["name"], event["canConvert"], event["cantConvertReason"], event["canDelete"])
        for event in events
    ] == [
        ("Plain", True, None, False),
        ("Sells passes", False, HAS_PASSES, False),
        ("Has a bracket", False, STAFF_BUILT, False),
        ("Called off", False, None, True),
    ]
