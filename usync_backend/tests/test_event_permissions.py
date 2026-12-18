from typing import get_args

import httpx
import pytest

from app.services import event_permissions
from tests.support.event_permissions import (
    ACTIONS,
    ALLOWED,
    EVENT_KINDS,
    ROLES,
    EventKind,
    Outcome,
    Refused,
    Role,
    Shows,
    act,
    matches,
    row,
)

# Who may do what to an event today (#228, spec #32): every named action, for every role, on a
# hosted event and on a listed LAN bracket where the action applies. Pinned to today's code, so
# #32's later tickets keep it green; only its 3 listed behaviour changes flip rows.
#
# PERMISSIONS[action][event kind][role] is the outcome: ALLOWED (any 2xx), Refused(status, part of
# the detail), or for event views what they Show. row(default, **exceptions) spells out each row.
# tests/support/event_permissions.py builds each action's world and makes its request.

NOT_FOUND = Refused(404, "Event not found.")
LISTED_BEST_OF_ONLY = Refused(
    409, "A listed LAN's bracket only lets uSync staff change its best of"
)
LISTED_ENTRANTS = Refused(409, "Change a listed LAN bracket's entrants from its staff pass page.")
SIDE_ACTIONS = Refused(
    403, "uSync staff enter this bracket's results, so teams can't report, dispute or chat here."
)
ADMIN_NOT_FOUND = Refused(404, "Admin not found.")
INVITE_NOT_FOUND = Refused(404, "Invite not found.")
SIGNUPS_CLOSED = Refused(409, "Sign-ups are closed.")
RUNS_IT_CANT_SIGN_UP = Refused(409, "You're helping run this event, so you can't sign up for it.")
RUNS_IT_CANT_PLAY = Refused(409, "is helping run this event, so they can't play in it.")
RUNS_IT_CANT_BE_PUBLISHED = Refused(409, "has a player who's running this event.")
TEAM_NOT_FOUND = Refused(404, "Team not found.")
ONLY_TEAM_LEADS_ENTER = Refused(403, "Only the team's owner or a captain can enter it.")
ONLY_TEAM_LEADS_PICK = Refused(403, "Only the team's owner or a captain can pick its players.")
ONLY_TEAM_LEADS_UNREGISTER = Refused(403, "Only the team's owner or a captain can unregister it.")
NOT_SIGNED_UP = Refused(404, "You're not signed up.")
NOT_IN_MATCH = Refused(
    403, "Only a player in this match (or the team's owner or captain) can do that."
)
NOT_IN_CHAT = Refused(403, "You're not in this chat.")
NO_ENTRY_FEE = Refused(409, "This event has no entry fee to pay.")
STAFF_ONLY = Refused(403, "Admins only")
MONEY_STAFF_ONLY = Refused(403, "Only admins allowed to manage money can do this.")
NOT_A_LISTED_BRACKET = Refused(404, "No listed LAN bracket has this id.")

# The shown host isn't among them: the event owner decides who can't play (#234), and the profile
# shown as host gives its account nothing.
CANT_PLAY: tuple[Role, ...] = (
    "event_owner",
    "accepted_event_admin",
    "pending_event_admin",
)


def can_play(refusal: Refused) -> dict[Role, Outcome]:
    """Allowed, except for the accounts that can't play: the owner and event admins."""

    return row(ALLOWED, **{role: refusal for role in CANT_PLAY})


def managers(default: Outcome, outcome: Outcome, kind: EventKind) -> dict[Role, Outcome]:
    """
    The event's managers get `outcome`: its owner and accepted event admins, and on a listed LAN
    bracket uSync staff (with or without money access) too.
    """

    staff = {"usync_staff": outcome, "money_staff": outcome} if kind == "listed" else {}
    return row(default, event_owner=outcome, accepted_event_admin=outcome, **staff)


def managing(listed: Outcome = ALLOWED) -> dict[EventKind, dict[Role, Outcome]]:
    """Managers may; everyone else gets 404. `listed` is what managers get on a listed bracket."""

    return {
        "hosted": managers(NOT_FOUND, ALLOWED, "hosted"),
        "listed": managers(NOT_FOUND, listed, "listed"),
    }


def staff_route(hosted: Refused | None = None) -> dict[EventKind, dict[Role, Outcome]]:
    """A uSync staff admin route: staff may; others 403. `hosted`: what staff get on one."""

    listed = row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED)
    if hosted is None:
        return {"listed": listed}
    return {"hosted": row(STAFF_ONLY, usync_staff=hosted, money_staff=hosted), "listed": listed}


PERMISSIONS: dict[str, dict[EventKind, dict[Role, Outcome]]] = {
    # ---- managing the event ----
    "edit_best_of": managing(),
    "edit_other_details": managing(listed=LISTED_BEST_OF_ONLY),
    "delay": managing(),
    "remove_entrant": managing(listed=LISTED_ENTRANTS),
    "save_draft": managing(),
    "publish": managing(),
    "reset_draft": managing(),
    "rule_on_match": managing(),
    "see_decisions": managing(),
    "revert_ruling": managing(),
    "see_issue_queue": managing(),
    "claim_issue": managing(),
    "dismiss_issue": managing(),
    "join_match_chat": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED, accepted_event_admin=ALLOWED),
        # The side-action refusal comes first, for everyone.
        "listed": row(SIDE_ACTIONS),
    },
    "delete_event": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED),
        "listed": row(NOT_FOUND, event_owner=ALLOWED, money_staff=ALLOWED),
    },
    "invite_event_admin": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED),
        "listed": row(NOT_FOUND, event_owner=ALLOWED, money_staff=ALLOWED),
    },
    # Removing the pending admin: by the owner, or the admin stepping down.
    "remove_pending_event_admin": {
        "hosted": row(ADMIN_NOT_FOUND, event_owner=ALLOWED, pending_event_admin=ALLOWED),
        "listed": row(
            ADMIN_NOT_FOUND,
            event_owner=ALLOWED,
            pending_event_admin=ALLOWED,
            money_staff=ALLOWED,
        ),
    },
    "remove_accepted_event_admin": {
        "hosted": row(ADMIN_NOT_FOUND, event_owner=ALLOWED, accepted_event_admin=ALLOWED),
        "listed": row(
            ADMIN_NOT_FOUND,
            event_owner=ALLOWED,
            accepted_event_admin=ALLOWED,
            money_staff=ALLOWED,
        ),
    },
    "cancel_event": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED),
        "listed": row(NOT_FOUND, event_owner=ALLOWED),
    },
    # Accepting the pending admin's invite.
    "accept_admin_invite": {
        "hosted": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
        "listed": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
    },
    "decline_admin_invite": {
        "hosted": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
        "listed": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
    },
    # ---- entering and playing (the team's entry) ----
    "register": {
        "hosted": row(
            TEAM_NOT_FOUND,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_ENTER,
            **{role: RUNS_IT_CANT_SIGN_UP for role in CANT_PLAY},
        ),
        "listed": row(SIGNUPS_CLOSED),
    },
    "request_auto_pay": {
        "hosted": row(
            TEAM_NOT_FOUND,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_ENTER,
        ),
        "listed": row(NO_ENTRY_FEE),
    },
    "set_roster": {
        "hosted": row(
            NOT_IN_MATCH,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_PICK,
        ),
        "listed": row(NOT_IN_MATCH),
    },
    "pull_out": {
        "hosted": row(
            NOT_SIGNED_UP,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_UNREGISTER,
        ),
        "listed": row(NOT_SIGNED_UP),
    },
    # In a solo event the picked player can pull their own entry out too.
    "pull_out_of_solo_event": {
        "hosted": row(
            NOT_SIGNED_UP, team_owner=ALLOWED, team_captain=ALLOWED, picked_player=ALLOWED
        ),
    },
    # The team is a side of r0m0.
    "report_result": {
        "hosted": row(
            NOT_IN_MATCH, team_owner=ALLOWED, team_captain=ALLOWED, picked_player=ALLOWED
        ),
        "listed": row(SIDE_ACTIONS),
    },
    "report_no_show": {
        "hosted": row(
            NOT_IN_MATCH, team_owner=ALLOWED, team_captain=ALLOWED, picked_player=ALLOWED
        ),
        "listed": row(SIDE_ACTIONS),
    },
    "dispute_after_advancing": {
        "hosted": row(
            NOT_IN_MATCH, team_owner=ALLOWED, team_captain=ALLOWED, picked_player=ALLOWED
        ),
        "listed": row(SIDE_ACTIONS),
    },
    # Only the picked players are in a match's chat until a manager joins.
    "call_admin": {
        "hosted": row(NOT_IN_CHAT, picked_player=ALLOWED),
        "listed": row(SIDE_ACTIONS),
    },
    # ---- who can't play: the event owner and every invited admin ----
    "register_own_team": {"hosted": can_play(RUNS_IT_CANT_SIGN_UP)},
    "be_picked_to_play": {"hosted": can_play(RUNS_IT_CANT_PLAY)},
    "publish_with_them_playing": {"hosted": can_play(RUNS_IT_CANT_BE_PUBLISHED)},
    # ---- what event views show: canManage, isEventOwner ----
    "event_page": {
        "hosted": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
        ),
        "listed": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
            usync_staff=Shows(True, False),
            money_staff=Shows(True, False),
        ),
    },
    "event_lists": {
        "hosted": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
        ),
        # Same answer as the event page: staff manage a listed LAN bracket (#32).
        "listed": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
            usync_staff=Shows(True, False),
            money_staff=Shows(True, False),
        ),
    },
    # ---- uSync staff's admin routes ----
    "staff_create_listed_bracket": staff_route(),
    "staff_list_entrants": staff_route(),
    "staff_add_entrant": staff_route(),
    "staff_change_entrant": staff_route(),
    "staff_remove_entrant": staff_route(),
    # Any event, hosted too.
    "staff_reset_bracket": {
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
        "listed": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "staff_cancel_event": {
        "hosted": row(STAFF_ONLY, usync_staff=MONEY_STAFF_ONLY, money_staff=ALLOWED),
        "listed": row(STAFF_ONLY, usync_staff=MONEY_STAFF_ONLY, money_staff=ALLOWED),
    },
    "staff_preview_playoff": staff_route(hosted=NOT_A_LISTED_BRACKET),
    "staff_check_playoff": staff_route(hosted=NOT_A_LISTED_BRACKET),
    "staff_build_playoff": staff_route(hosted=NOT_A_LISTED_BRACKET),
    "staff_reset_playoff": staff_route(hosted=NOT_A_LISTED_BRACKET),
}

CASES = [
    pytest.param(action, kind, role, id=f"{action}-{kind}-{role}")
    for action, kinds in PERMISSIONS.items()
    for kind in kinds
    for role in ROLES
]


def test_every_named_action_in_the_permissions_module_has_a_rule():
    assert set(event_permissions.RULES) == set(get_args(event_permissions.Action))


def test_every_action_has_a_row_for_every_role():
    assert set(PERMISSIONS) == set(ACTIONS)
    for action, kinds in PERMISSIONS.items():
        assert set(kinds) <= set(EVENT_KINDS), action
        for kind, outcomes in kinds.items():
            assert set(outcomes) == set(ROLES), (action, kind)


@pytest.mark.parametrize(("action", "kind", "role"), CASES)
async def test_who_may_act_on_an_event(
    client: httpx.AsyncClient, fake_realtime: None, action: str, kind: EventKind, role: Role
):
    expected = PERMISSIONS[action][kind][role]

    observed = await act(client, action, kind, role)

    assert matches(expected, observed), f"expected {expected}, got {observed}"
