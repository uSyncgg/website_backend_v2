from typing import get_args

import httpx
import pytest

from app.services import event_permissions
from tests.support.event_permissions import ALLOWED, DROPPED, Outcome, Refused, matches
from tests.support.event_stages import (
    ACTIONS,
    LISTED_ACTIONS,
    LISTED_STAGES,
    STAGES,
    ListedStage,
    Stage,
    act,
    act_on_listed,
    build_bracket_in,
)
from tests.support.fake_stripe import FakeStripe

# When a hosted event allows each stage-gated action today (#255, spec #28): every action, in
# every Event Stage, done by a role whose permission check passes, so only the stage decides.
# Pinned to today's code, gaps included, so moving the guards into the lifecycle module keeps it
# green. Only #28's listed behaviour changes flip rows, each marked "Flips" below:
#   #260 delay is refused once Live.
#   #261 the paid_out world shows stage paid_out (tests/support/event_stages.py check_reached).
#   #262 folded Registration Closed into Seeding: the seeding_no_draft world, whose rows stayed.
#   #263 the seeding world's draft closes sign-ups, so register is refused there.
#
# STAGE_TABLE[action][stage] is the outcome: ALLOWED (any 2xx), DROPPED (2xx, the edit ignored), or
# Refused(status, part of the detail). stages(default, **exceptions) spells out each row.
# tests/support/event_stages.py builds each stage's world and makes the action's request. Worlds
# past Live have every match ruled on, so some refusals there come from the match, not the stage.

CANCELLED = Refused(409, "This event was cancelled.")
PAID_OUT = Refused(409, "This event has paid out its prizes, so it can't be changed.")
NOT_LIVE = Refused(409, "The bracket isn't live yet.")
NO_MATCH = Refused(404, "Match not found.")
SIGNUPS_CLOSED = Refused(409, "Sign-ups are closed.")
CANT_REOPEN = Refused(409, "The bracket is live, so sign-ups can't reopen.")
ENTRANTS_LOCKED = Refused(409, "The bracket is live, so the entrant list is locked.")
ALREADY_LIVE = Refused(409, "The bracket is already live. Reset it to reseed.")
NO_SEEDING = Refused(409, "Save a seeding first.")
DRAFT_ONLY = Refused(409, "The bracket is published, so it can't be reset.")
NO_BRACKET = Refused(409, "This event has no bracket.")
HAS_RESULT = Refused(409, "A match in this bracket already has a result, so it can't be reset.")
ROSTER_LOCKED = Refused(409, "The event has started, so its roster is locked.")
CANT_UNREGISTER = Refused(409, "The bracket is live - you can't unregister now.")
FINISHED = Refused(409, "The event is finished, so it can't be cancelled.")
CANCEL_FIRST = Refused(409, "Cancel this event first, then delete it.")
WENT_LIVE = Refused(409, "This event went live, so only uSync can delete it.")
HAS_MONEY = Refused(409, "Money has been paid into this event, so it can't be deleted.")
NO_ENTRY_FEE = Refused(409, "This event has no entry fee to pay.")

BEFORE_LIVE: tuple[Stage, ...] = ("registration", "seeding_no_draft", "seeding")


def stages(default: Outcome, **by_stage: Outcome) -> dict[Stage, Outcome]:
    """Every stage's outcome: `default`, except the stages named."""

    unknown = set(by_stage) - set(STAGES)
    assert not unknown, f"Not stages: {unknown}"
    return {stage: by_stage.get(stage, default) for stage in STAGES}


def read_only(default: Outcome = ALLOWED, **by_stage: Outcome) -> dict[Stage, Outcome]:
    """Refused once Paid-Out or Cancelled, which event loading refuses for every locked change."""

    return stages(default, **({"paid_out": PAID_OUT, "cancelled": CANCELLED} | by_stage))


def until_live(refusal: Refused) -> dict[Stage, Outcome]:
    """Allowed before Live; refused once Live or Completed."""

    return read_only(refusal, **{stage: ALLOWED for stage in BEFORE_LIVE})


def once_live(after: Outcome = ALLOWED, complete: Outcome | None = None) -> dict[Stage, Outcome]:
    """Refused before Live as not live yet; `after` once Live (and Completed unless given)."""

    exceptions = {stage: NOT_LIVE for stage in BEFORE_LIVE} | {"live": after}
    return read_only(after if complete is None else complete, **exceptions)


STAGE_TABLE: dict[str, dict[Stage, Outcome]] = {
    # ---- managing the event ----
    "edit_best_of": read_only(live=DROPPED, complete=DROPPED),
    "edit_other_details": read_only(),
    "change_images": read_only(),
    # Closing when already closed, or once Live, is a 2xx that changes nothing visible.
    "close_signups": read_only(),
    # In Registration Open it's a 2xx no-op.
    "reopen_signups": read_only(live=CANT_REOPEN, complete=CANT_REOPEN),
    # Flipped (#260): Live and Completed are refused.
    "delay": until_live(Refused(409, "The bracket is live, so the start can't be delayed.")),
    "move_to_another_timezone": until_live(
        Refused(409, "The bracket is live, so only uSync can move this event to another timezone.")
    ),
    "move_any_to_another_timezone": read_only(),
    "remove_entrant": until_live(ENTRANTS_LOCKED),
    "save_draft": until_live(ALREADY_LIVE),
    # Live and Completed are a 2xx that changes nothing (the spec's table says Seeding only; not
    # among its behaviour changes).
    "publish": read_only(registration=NO_SEEDING, seeding_no_draft=NO_SEEDING),
    # With no draft it's a 2xx that changes nothing.
    "reset_draft": until_live(DRAFT_ONLY),
    "rule_on_match": once_live(),
    "revert_ruling": once_live(),
    # Not locked, so allowed even once Paid-Out or Cancelled (the spec's "every other action" says
    # neither; not among its behaviour changes).
    "see_decisions": stages(ALLOWED),
    "see_issue_queue": stages(ALLOWED),
    "claim_issue": stages(ALLOWED),
    "dismiss_issue": stages(ALLOWED),
    "join_match_chat": stages(ALLOWED, **{stage: NO_MATCH for stage in BEFORE_LIVE}),
    # The cancelled world was Live first.
    "delete_event": read_only(
        CANCEL_FIRST, live=WENT_LIVE, complete=WENT_LIVE, cancelled=WENT_LIVE
    ),
    "invite_event_admin": read_only(),
    "remove_event_admin": read_only(),
    "step_down_as_event_admin": read_only(),
    # Not locked, as see_decisions.
    "accept_admin_invite": stages(ALLOWED),
    "decline_admin_invite": stages(ALLOWED),
    # Cancelling a cancelled event is a 2xx that changes nothing.
    "cancel_event": read_only(complete=FINISHED, cancelled=ALLOWED),
    # Only a listed event converts.
    "convert_event": stages(Refused(409, "This event is already hosted on uSync.")),
    # Only a listing can be claimed.
    "approve_event_claim": stages(
        Refused(409, "uSync hosts this event now, so it can't be claimed.")
    ),
    "reject_event_claim": stages(ALLOWED),
    # Its entries and money need someone behind them.
    "undo_event_claim": stages(
        Refused(409, "uSync hosts this event now, so its owner can't be removed.")
    ),
    # ---- entering and playing ----
    # Flipped (#263): Seeding is refused with SIGNUPS_CLOSED.
    "register": read_only(SIGNUPS_CLOSED, registration=ALLOWED),
    # Not locked: its own cancelled check refuses Cancelled, and nothing refuses Paid-Out.
    "request_auto_pay": stages(ALLOWED, cancelled=NO_ENTRY_FEE),
    "set_roster": until_live(ROSTER_LOCKED),
    "pull_out": until_live(CANT_UNREGISTER),
    "pull_out_of_solo_event": until_live(CANT_UNREGISTER),
    # Once Completed every match is decided, so the match refuses it.
    "report_result": once_live(
        complete=Refused(409, "You can only report your own match while it's being played.")
    ),
    "report_no_show": once_live(
        complete=Refused(409, "You can only report a no-show in your own match.")
    ),
    "dispute_after_advancing": once_live(
        complete=Refused(409, "The next match has already been reported, so this result stands.")
    ),
    # Not locked, as see_decisions.
    "call_admin": stages(ALLOWED, **{stage: NO_MATCH for stage in BEFORE_LIVE}),
    # ---- uSync staff's admin routes ----
    # A draft is thrown away (the spec's table says Live and Completed only; not among its
    # behaviour changes).
    "reset_published_bracket": read_only(
        registration=NO_BRACKET, seeding_no_draft=NO_BRACKET, complete=HAS_RESULT
    ),
    "cancel_any_event": read_only(cancelled=ALLOWED),
    # Only the money refuses it: an event can't be Paid-Out without having held some.
    "delete_any_event": stages(ALLOWED, paid_out=HAS_MONEY),
}

# A listed event's own stage decides these, by the same rules of the table above, except that its
# bracket's entrants go by the bracket's progress and are only locked by the LAN's cancellation.
CONTACT_USYNC = Refused(
    409, "This event has started, so only uSync can cancel it. Contact uSync support."
)
CANT_DELETE_STARTED = Refused(
    409, "This event has started, so only uSync can delete it. Contact uSync support."
)
STAFF_BUILT = Refused(409, "uSync staff built this event's bracket, so only uSync can delete it.")
CANT_DELAY_STARTED = Refused(
    409, "This event has started, so only uSync can delay it. Contact uSync support."
)


def listed_stages(default: Outcome, **by_stage: Outcome) -> dict[ListedStage, Outcome]:
    unknown = set(by_stage) - set(LISTED_STAGES)
    assert not unknown, f"Not stages: {unknown}"
    return {stage: by_stage.get(stage, default) for stage in LISTED_STAGES}


# The stage allows it while Upcoming, where only its passes refuse it: LANs without any converting
# are in test_converting_to_hosted.py.
CONVERTING = listed_stages(
    Refused(409, "LANs with passes on uSync can't be converted to hosted yet."),
    underway=Refused(409, "This event has started, so it can't be converted to hosted."),
    complete=Refused(409, "This event is over, so it can't be converted to hosted."),
    cancelled=Refused(409, "This event was cancelled, so it can't be converted to hosted."),
)

CANT_MOVE_STARTED = Refused(
    409, "This event has started, so only uSync can move its start. Contact uSync support."
)
UNTIL_OVER = listed_stages(
    ALLOWED,
    complete=Refused(409, "This event is over, so it can't be changed."),
    cancelled=CANCELLED,
)

LISTED_STAGE_TABLE: dict[str, dict[ListedStage, Outcome]] = {
    # Cancelling a cancelled event is a 2xx that changes nothing.
    "cancel_event": listed_stages(ALLOWED, underway=CONTACT_USYNC, complete=CONTACT_USYNC),
    "cancel_event_through_its_bracket": listed_stages(
        ALLOWED, underway=CONTACT_USYNC, complete=CONTACT_USYNC
    ),
    "change_images": UNTIL_OVER,
    "edit_listed_details": UNTIL_OVER,
    "edit_any_listed_details": listed_stages(ALLOWED, cancelled=CANCELLED),
    "change_any_images": listed_stages(ALLOWED, cancelled=CANCELLED),
    "move_listed_start": UNTIL_OVER | {"underway": CANT_MOVE_STARTED},
    "move_any_listed_start": listed_stages(ALLOWED, cancelled=CANCELLED),
    "set_past_listed_start": listed_stages(ALLOWED, cancelled=CANCELLED),
    "verify_listed_event": listed_stages(ALLOWED, cancelled=CANCELLED),
    "write_listed_search_text": listed_stages(ALLOWED, cancelled=CANCELLED),
    "move_listed_lan_to_canada": listed_stages(ALLOWED, cancelled=CANCELLED),
    "move_to_another_timezone": UNTIL_OVER | {"underway": CANT_MOVE_STARTED},
    "move_any_to_another_timezone": listed_stages(ALLOWED, cancelled=CANCELLED),
    # Staff look at any of them, to cancel or delete it too.
    "see_listed_details": listed_stages(ALLOWED),
    # Past Events too.
    "approve_event_claim": listed_stages(
        ALLOWED, cancelled=Refused(409, "This event was cancelled, so it can't be claimed.")
    ),
    "reject_event_claim": listed_stages(ALLOWED),
    "undo_event_claim": listed_stages(ALLOWED),
    "convert_event": CONVERTING,
    "see_conversion_form": CONVERTING,
    "cancel_any_event": listed_stages(ALLOWED),
    # A LAN without a bracket. The cancelled world was cancelled long before its start.
    "delete_event": listed_stages(
        CANCEL_FIRST,
        underway=CANT_DELETE_STARTED,
        complete=CANT_DELETE_STARTED,
        cancelled=ALLOWED,
    ),
    "delete_event_with_a_bracket": listed_stages(STAFF_BUILT),
    "delete_any_event": listed_stages(ALLOWED),
    # Its owner can't make a LAN that has started Upcoming again.
    "delay": listed_stages(
        ALLOWED,
        underway=CANT_DELAY_STARTED,
        complete=CANT_DELAY_STARTED,
        cancelled=CANCELLED,
    ),
    "delay_any_lan": listed_stages(ALLOWED, cancelled=CANCELLED),
    "delete_listed_bracket": listed_stages(ALLOWED, cancelled=CANCELLED),
    "see_listed_bracket_entrants": listed_stages(ALLOWED),
    "add_listed_bracket_entrant": listed_stages(ALLOWED, cancelled=CANCELLED),
    "change_listed_bracket_entrant": listed_stages(ALLOWED, cancelled=CANCELLED),
    "remove_listed_bracket_entrant": listed_stages(ALLOWED, cancelled=CANCELLED),
}
CREATE_LISTED_BRACKET = listed_stages(
    ALLOWED, cancelled=Refused(409, "This LAN was cancelled, so it can't have a bracket.")
)

CASES = [
    pytest.param(action, stage, id=f"{action}-{stage}")
    for action in STAGE_TABLE
    for stage in STAGES
]

# The permissions module's named actions walked by rows named otherwise: one request can check
# several actions, and one action can need several requests. Every other action is walked by its
# own row, unless NOT_STAGE_GATED names it.
ROWS_OF_ACTION: dict[str, tuple[str, ...]] = {
    "edit_details": ("edit_other_details", "change_images", "close_signups", "reopen_signups"),
    "change_hosts_money": ("edit_other_details", "reopen_signups"),
    "edit_listed_details": ("edit_listed_details", "change_images"),
    "edit_any_listed_details": (
        "edit_any_listed_details",
        "change_any_images",
        "move_any_listed_start",
        "move_any_to_another_timezone",
    ),
    "move_listed_start": ("move_listed_start", "move_to_another_timezone"),
    "move_any_listed_start": ("move_any_listed_start", "move_any_to_another_timezone"),
    # The stage worlds are LANs.
    "move_league_between_parents": ("edit_any_listed_details",),
    "move_hosted_start": ("move_to_another_timezone",),
    "move_any_hosted_start": ("move_any_to_another_timezone",),
    "side_action": (
        "join_match_chat",
        "report_result",
        "report_no_show",
        "dispute_after_advancing",
        "call_admin",
    ),
    "sign_up_to_play": ("register",),
    "be_picked_to_play": ("register",),
    "be_published_playing": ("publish",),
    "be_invited_as_event_admin": ("invite_event_admin",),
    "be_invited_while_signed_up": ("invite_event_admin",),
    # The stage worlds hold prize money.
    "cancel_event_that_held_money": ("cancel_any_event",),
}

NOT_STAGE_GATED: frozenset[str] = frozenset(
    {
        # Views, shown in every stage.
        "manage_event",
        "act_as_event_owner",
        "see_address",
        # Before there's an event.
        "post_listed_event",
        "post_hosted_event",
        # Not an event.
        "manage_league_parent",
        "post_unowned_event",
        "search_addresses_as_staff",
        "find_listed_events",
        "see_event_claims",
        # Only on a listed LAN's bracket, in any stage of either.
        "reconcile_listed_bracket_entrants",
        "preview_playoff",
        "check_playoff",
        "build_playoff",
        "reset_playoff",
    }
)


@pytest.mark.parametrize("action", get_args(event_permissions.Action))
def test_every_named_action_in_the_permissions_module_has_a_row(action: str):
    if action in NOT_STAGE_GATED:
        return
    walked = {*STAGE_TABLE, *LISTED_STAGE_TABLE, "create_listed_bracket"}
    assert set(ROWS_OF_ACTION.get(action, (action,))) <= walked


def test_every_action_has_a_row_for_every_stage():
    assert NOT_STAGE_GATED <= set(get_args(event_permissions.Action))
    assert set(STAGE_TABLE) == set(ACTIONS)
    for action, outcomes in STAGE_TABLE.items():
        assert set(outcomes) == set(STAGES), action
    assert set(LISTED_STAGE_TABLE) == set(LISTED_ACTIONS)


@pytest.mark.parametrize(("action", "stage"), CASES)
async def test_when_an_event_allows_an_action(
    client: httpx.AsyncClient,
    fake_realtime: None,
    fake_stripe: FakeStripe,
    action: str,
    stage: Stage,
):
    expected = STAGE_TABLE[action][stage]

    observed = await act(client, fake_stripe, action, stage)

    assert matches(expected, observed), f"expected {expected}, got {observed}"


@pytest.mark.parametrize("stage", LISTED_STAGES)
@pytest.mark.parametrize("action", LISTED_STAGE_TABLE)
async def test_when_a_listed_event_allows_an_action(
    client: httpx.AsyncClient, action: str, stage: ListedStage
):
    expected = LISTED_STAGE_TABLE[action][stage]

    observed = await act_on_listed(client, action, stage)

    assert matches(expected, observed), f"expected {expected}, got {observed}"


@pytest.mark.parametrize("stage", LISTED_STAGES)
async def test_when_a_listed_lan_can_be_given_a_bracket(
    client: httpx.AsyncClient, stage: ListedStage
):
    expected = CREATE_LISTED_BRACKET[stage]

    observed = await build_bracket_in(client, stage)

    assert matches(expected, observed), f"expected {expected}, got {observed}"
