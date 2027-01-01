"""
Stage worlds and actions for the event stage table (tests/test_event_stages.py).

A stage world is the event permissions table's hosted world (tests/support/event_permissions.py),
with prize money so it can pay out, moved into one Event Stage. An action is done there by a role
that passes the permission check, and reports what happened as an Outcome.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any, Literal, get_args

import httpx
from sqlalchemy import update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents, EventIssues
from app.models.host_data import Events
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, create_staff
from tests.support.event_issues import let_no_shows_be_reported
from tests.support.event_permissions import ACTIONS as PERMISSION_ACTIONS
from tests.support.event_permissions import (
    DROPPED,
    Allowed,
    Outcome,
    Role,
    World,
    account_for,
    build_world,
    outcome_of,
)
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    award,
    decisions,
    publish_bracket,
    ready_matches,
    report_result,
    rule,
    save_draft_bracket,
)
from tests.support.listed_brackets import create_bracket
from tests.support.passes import Lan, add_tier, create_lan
from tests.support.responses import json_object
from tests.support.whole_events import staff_cancel

# The stages, as the event page's `stage` shows them.
# Seeding has two worlds: seeding_no_draft (sign-ups closed, no draft) and seeding (a draft).
Stage = Literal[
    "registration", "seeding_no_draft", "seeding", "live", "complete", "paid_out", "cancelled"
]
STAGES: tuple[Stage, ...] = get_args(Stage)

# So the event can reach Paid-Out: a free event is never paid out.
GUARANTEE_CENTS = 1000


# ---- the world ---------------------------------------------------------------------

Prepare = Callable[[httpx.AsyncClient, World], Awaitable[None]]


async def _nothing(client: httpx.AsyncClient, world: World) -> None:
    pass


async def _event_page(client: httpx.AsyncClient, world: World) -> dict[str, Any]:
    return json_object(await client.get(world.url, headers=world.owner.headers))


async def _edit(client: httpx.AsyncClient, world: World, **changes: Any) -> None:
    response = await client.patch(world.url, json=changes, headers=world.owner.headers)
    assert response.status_code == 200, response.text


async def _finish(client: httpx.AsyncClient, world: World) -> None:
    """The owner rules side a the winner of every match left, until the bracket completes."""

    page = await _event_page(client, world)
    while page["stage"] != "complete":
        codes = ready_matches(page)
        assert codes, "The bracket has no match left to rule on but isn't complete."
        for code in codes:
            page = await rule(client, world, code, award("a", best_of=3), world.owner)


async def _pay_out(world: World) -> None:
    """The sweeper pays the event out, its standings made old enough first."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketEvents)
            .where(BracketEvents.id == world.event_id)
            .values(payout_due_at=clock.now() - timedelta(minutes=1))
        )
    await sweep_once()


async def reach(client: httpx.AsyncClient, world: World, stage: Stage, when_live: Prepare) -> None:
    """
    Moves the new world into the stage through the API, where it can. `when_live` runs once the
    bracket is published, before the event moves on.
    """

    if stage == "registration":
        return
    if stage == "seeding_no_draft":
        await _edit(client, world, registrationOpen=False)
        return
    seeds = [str(entry_id) for entry_id in world.entrant_ids]
    saved = await save_draft_bracket(client, world, seeds, world.owner)
    assert saved.status_code == 200, saved.text
    if stage == "seeding":
        return
    published = await publish_bracket(client, world, world.owner)
    assert published.status_code == 200, published.text
    await when_live(client, world)
    if stage == "cancelled":
        cancelled = await client.post(f"{world.url}/cancel", headers=world.owner.headers)
        assert cancelled.status_code == 200, cancelled.text
    elif stage in ("complete", "paid_out"):
        await _finish(client, world)
        if stage == "paid_out":
            await _pay_out(world)


async def check_reached(client: httpx.AsyncClient, world: World, stage: Stage) -> None:
    page = await _event_page(client, world)
    paid_out = page["money"]["paidOutAt"] is not None
    if stage == "paid_out":
        expected = ("paid_out", True)
    elif stage == "seeding_no_draft":
        expected = ("seeding", False)
        assert page["bracket"] is None, page
    else:
        expected = (stage, False)
    assert (page["stage"], paid_out) == expected, page


# ---- what an action needs ----------------------------------------------------------


async def _let_no_shows_be_reported(client: httpx.AsyncClient, world: World) -> None:
    await let_no_shows_be_reported(world)


async def _decide_by_reports(client: httpx.AsyncClient, world: World) -> None:
    """r0m0 is the team (seed 1) against the last rival (seed 4); both sides report a 2-0 win."""

    for reporter in (world.picked_player, world.rival_captains[-1]):
        reported = await report_result(client, world, reporter, "r0m0", 2, 0)
        assert reported.status_code == 200, reported.text


async def _rule_first_match(client: httpx.AsyncClient, world: World) -> None:
    await rule(client, world, "r0m0", award("a", best_of=3), world.owner)


async def _open_issue(client: httpx.AsyncClient, world: World) -> None:
    """A help request, written in once the stage is reached so it can't hold up the payout."""

    async with AsyncSessionLocal.begin() as db:
        issue = EventIssues(id=uuid.uuid4(), event_id=world.event_id, type="admin_requested")
        db.add(issue)
    world.issue_id = issue.id


async def _find_newest_decision(client: httpx.AsyncClient, world: World) -> None:
    """The newest ruling; before Live there's none, so a made-up id."""

    newest = await decisions(client, world, world.owner)
    world.decision_id = newest[0]["id"] if newest else str(uuid.uuid4())


# ---- actions -----------------------------------------------------------------------

Perform = Callable[[httpx.AsyncClient, World, Account], Awaitable[Outcome]]


def _edit_request(changes: dict[str, Any]) -> Perform:
    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        response = await client.patch(world.url, json=changes, headers=actor.headers)
        return outcome_of(response)

    return perform


async def _edit_best_of(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    response = await client.patch(world.url, json={"bestOf": 5}, headers=actor.headers)
    outcome = outcome_of(response)
    if isinstance(outcome, Allowed) and response.json()["bestOf"] != 5:
        return DROPPED
    return outcome


async def _rule_on_furthest_match(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """
    A ruling on the furthest round's first match: r0m0 while Live, the final once Completed,
    where ruling on an earlier match is refused because the match it fed was played.
    """

    bracket = (await _event_page(client, world))["bracket"]
    codes = (bracket or {}).get("matches") or ["r0m0"]
    rounds = {code: _round_and_slot(code) for code in codes}
    furthest = max(rounds, key=lambda code: (rounds[code][0], -rounds[code][1]))
    response = await client.post(
        f"{world.url}/matches/{furthest}/ruling", json=award("a", best_of=3), headers=actor.headers
    )
    return outcome_of(response)


def _round_and_slot(code: str) -> tuple[int, int]:
    round_, slot = code.removeprefix("r").split("m")
    return int(round_), int(slot)


@dataclass(frozen=True)
class Action:
    perform: Perform
    # A role whose permission check passes, so only the stage decides.
    role: Role = "event_owner"
    when_live: Prepare = _nothing
    # Runs once the stage is reached.
    then: Prepare = _nothing
    entered: bool = True
    team_size: int = 2
    entry_fee_cents: int | None = None
    # Holds no money, unless the stage needs some.
    free: bool = False


def _named(name: str, role: Role = "event_owner", **settings: Any) -> Action:
    """The event permissions table's request for the action."""

    return Action(PERMISSION_ACTIONS[name].perform, role, **settings)


ACTIONS: dict[str, Action] = {
    # ---- managing the event ----
    "edit_best_of": Action(_edit_best_of),
    "edit_other_details": _named("edit_other_details"),
    "change_images": _named("change_images"),
    "close_signups": Action(_edit_request({"registrationOpen": False})),
    "reopen_signups": Action(_edit_request({"registrationOpen": True})),
    "delay": _named("delay"),
    "move_to_another_timezone": _named("move_to_another_timezone"),
    "move_any_to_another_timezone": _named("move_to_another_timezone", "usync_staff"),
    "remove_entrant": _named("remove_entrant"),
    "save_draft": _named("save_draft"),
    "publish": _named("publish"),
    "reset_draft": _named("reset_draft"),
    "rule_on_match": Action(_rule_on_furthest_match),
    "see_decisions": _named("see_decisions"),
    "revert_ruling": _named(
        "revert_ruling", when_live=_rule_first_match, then=_find_newest_decision
    ),
    "see_issue_queue": _named("see_issue_queue", then=_open_issue),
    "claim_issue": _named("claim_issue", then=_open_issue),
    "dismiss_issue": _named("dismiss_issue", then=_open_issue),
    "join_match_chat": _named("join_match_chat"),
    "delete_event": _named("delete_event_before_cancelling_it", free=True),
    "invite_event_admin": _named("invite_event_admin"),
    "remove_event_admin": _named("remove_accepted_event_admin"),
    "step_down_as_event_admin": _named("remove_accepted_event_admin", role="accepted_event_admin"),
    "accept_admin_invite": _named("accept_admin_invite", role="pending_event_admin"),
    "decline_admin_invite": _named("decline_admin_invite", role="pending_event_admin"),
    "cancel_event": _named("cancel_event"),
    "convert_event": _named("convert_event"),
    "approve_event_claim": _named("approve_event_claim", role="usync_staff"),
    "reject_event_claim": _named("reject_event_claim", role="usync_staff"),
    "undo_event_claim": _named("undo_event_claim", role="usync_staff"),
    # ---- entering and playing ----
    # A team nobody in the world is on, entered by its owner.
    "register": _named("register_own_team", role="stranger"),
    "request_auto_pay": _named(
        "request_auto_pay", role="team_owner", entered=False, entry_fee_cents=500
    ),
    "set_roster": _named("set_roster", role="team_owner"),
    "pull_out": _named("pull_out", role="team_owner"),
    "pull_out_of_solo_event": _named("pull_out_of_solo_event", role="picked_player", team_size=1),
    "report_result": _named("report_result", role="picked_player"),
    "report_no_show": _named(
        "report_no_show", role="picked_player", when_live=_let_no_shows_be_reported
    ),
    "dispute_after_advancing": _named(
        "dispute_after_advancing", role="picked_player", when_live=_decide_by_reports
    ),
    "call_admin": _named("call_admin", role="picked_player"),
    # ---- uSync staff's admin routes ----
    "reset_published_bracket": _named("staff_reset_bracket", role="usync_staff"),
    "cancel_any_event": _named("staff_cancel_event", role="money_staff"),
    "delete_any_event": _named("delete_event_before_cancelling_it", role="usync_staff", free=True),
}


# ---- listed events -----------------------------------------------------------------

# The stages, as a listed event's page shows them.
ListedStage = Literal["upcoming", "underway", "complete", "cancelled"]
LISTED_STAGES: tuple[ListedStage, ...] = get_args(ListedStage)


async def reach_listed(client: httpx.AsyncClient, lan: Lan, stage: ListedStage) -> None:
    """Moves a LAN from years away into the stage, by its dates or by staff cancelling it."""

    today = clock.now().date()
    days = {"underway": (-1, 1), "complete": (-3, -2)}
    if stage in days:
        first, last = (today + timedelta(days=offset) for offset in days[stage])
        async with AsyncSessionLocal.begin() as db:
            await db.execute(
                update(Events)
                .where(Events.id == lan.event_id)
                .values(
                    starts_at=datetime.combine(first, time(), UTC), end_date=last, timezone="UTC"
                )
            )
    elif stage == "cancelled":
        json_object(await staff_cancel(client, lan.event_id, await create_staff()))
    page = json_object(await client.get(f"/events/lans/{lan.slug}/information"))
    assert page["stage"] == stage


@dataclass(frozen=True)
class ListedAction:
    """An action of the event permissions table on a listed LAN, with its bracket if it needs one."""

    name: str
    role: Role
    with_bracket: bool = True


LISTED_ACTIONS: dict[str, ListedAction] = {
    "cancel_event": ListedAction("cancel_event_by_event_id", "event_owner"),
    "cancel_event_through_its_bracket": ListedAction("cancel_event", "event_owner"),
    "change_images": ListedAction("change_images", "event_owner", with_bracket=False),
    "change_any_images": ListedAction("change_images", "usync_staff", with_bracket=False),
    "edit_listed_details": ListedAction("edit_listed_event", "event_owner", with_bracket=False),
    "edit_any_listed_details": ListedAction("edit_listed_event", "usync_staff"),
    "move_listed_start": ListedAction("move_listed_start", "event_owner"),
    "move_any_listed_start": ListedAction("move_listed_start", "usync_staff"),
    "set_past_listed_start": ListedAction("set_past_listed_start", "usync_staff"),
    "verify_listed_event": ListedAction("verify_listed_event", "usync_staff"),
    "write_listed_search_text": ListedAction("write_listed_search_text", "usync_staff"),
    "move_listed_lan_to_canada": ListedAction("move_listed_lan_to_canada", "usync_staff"),
    "move_to_another_timezone": ListedAction("move_to_another_timezone", "event_owner"),
    "move_any_to_another_timezone": ListedAction("move_to_another_timezone", "usync_staff"),
    "see_listed_details": ListedAction("see_listed_details", "usync_staff"),
    "approve_event_claim": ListedAction("approve_event_claim", "usync_staff"),
    "reject_event_claim": ListedAction("reject_event_claim", "usync_staff"),
    "undo_event_claim": ListedAction("undo_event_claim", "usync_staff"),
    "convert_event": ListedAction("convert_event", "event_owner", with_bracket=False),
    "see_conversion_form": ListedAction("see_conversion_form", "event_owner", with_bracket=False),
    "cancel_any_event": ListedAction("staff_cancel_event_by_event_id", "usync_staff"),
    "delete_event": ListedAction(
        "delete_event_before_cancelling_it", "event_owner", with_bracket=False
    ),
    "delete_event_with_a_bracket": ListedAction("delete_event_before_cancelling_it", "event_owner"),
    "delete_any_event": ListedAction("delete_event_before_cancelling_it", "usync_staff"),
    "delay": ListedAction("delay", "event_owner"),
    "delay_any_lan": ListedAction("delay", "usync_staff"),
    "delete_listed_bracket": ListedAction("delete_listed_bracket", "money_staff"),
    "see_listed_bracket_entrants": ListedAction("staff_list_entrants", "usync_staff"),
    "add_listed_bracket_entrant": ListedAction("staff_add_entrant", "usync_staff"),
    "change_listed_bracket_entrant": ListedAction("staff_change_entrant", "usync_staff"),
    "remove_listed_bracket_entrant": ListedAction("staff_remove_entrant", "usync_staff"),
}


async def act_on_listed(client: httpx.AsyncClient, name: str, stage: ListedStage) -> Outcome:
    """
    Moves a listed LAN into the stage, with a draft bracket if the action needs one, then has the
    action's role do it.
    """

    action = LISTED_ACTIONS[name]
    world = await build_world(client, "listed", "open", entered=False)
    if world.lan is None:
        raise ValueError("A listed world has a LAN.")
    if not action.with_bracket:
        money_staff = await account_for(world, "money_staff")
        removed = await client.delete(world.url, headers=money_staff.headers)
        assert removed.status_code == 204, removed.text
    await reach_listed(client, world.lan, stage)
    actor = await account_for(world, action.role)
    return await PERMISSION_ACTIONS[action.name].perform(client, world, actor)


async def build_bracket_in(client: httpx.AsyncClient, stage: ListedStage) -> Outcome:
    """Staff build a listed LAN's bracket, starting on its last day."""

    lan = await create_lan()
    await add_tier(lan, requires_team=True, team_size=2)
    await reach_listed(client, lan, stage)
    async with AsyncSessionLocal() as db:
        last_day = (await db.get_one(Events, lan.event_id)).end_date
    starts_at = f"{last_day}T18:00:00Z"
    staff = await create_staff(can_manage_money=False)
    return outcome_of(await create_bracket(client, staff, lan, starts_at=starts_at))


async def act(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, name: str, stage: Stage
) -> Outcome:
    """Builds the world, moves it into the stage, then has the action's role do it."""

    action = ACTIONS[name]
    world = await build_world(
        client,
        "hosted",
        "open",
        entered=action.entered,
        team_size=action.team_size,
        entry_fee_cents=action.entry_fee_cents,
        guarantee_cents=None if action.free and stage != "paid_out" else GUARANTEE_CENTS,
    )
    world.extra["invitee"] = await create_account()
    world.extra["fake_stripe"] = fake_stripe
    await reach(client, world, stage, action.when_live)
    await check_reached(client, world, stage)
    await action.then(client, world)
    actor = await account_for(world, action.role)
    return await action.perform(client, world, actor)
