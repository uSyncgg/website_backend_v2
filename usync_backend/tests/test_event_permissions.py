from typing import get_args

import httpx
import pytest

from app.services import event_permissions
from tests.support.event_permissions import (
    ACTIONS,
    ALLOWED,
    EVENT_KINDS,
    ROLES,
    EnteredStaff,
    EventKind,
    Outcome,
    Reconciles,
    Refused,
    Role,
    Shows,
    StaffRole,
    act,
    matches,
    row,
)
from tests.support.fake_stripe import FakeStripe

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
NOT_REGISTERED = Refused(404, "You're not registered.")
NOT_IN_MATCH = Refused(403, "Only a player in this match can do that.")
NOT_IN_CHAT = Refused(403, "You're not in this chat.")
NO_ENTRY_FEE = Refused(409, "This event has no entry fee to pay.")
LAN_STARTED = Refused(409, "This event has started, so only uSync can delay it.")
CANT_MOVE_START = Refused(409, "This event has started, so only uSync can move its start.")
HOSTED_START_PASSED = Refused(
    409, "This event's start has passed, so it can't move to another timezone."
)
HOSTED_NOT_LISTED = Refused(409, "uSync hosts this event, so it isn't edited as a listed one.")
CANCEL_FIRST = Refused(409, "Cancel this event first, then delete it.")
STAFF_ONLY = Refused(403, "Admins only")
ENTERED_STAFF = Refused(
    403, "You're entered in this event, so you can't act on it as uSync staff. Ask another"
)
STAFFS_FIELD = "Only uSync staff can change this."
MONEY_STAFF_ONLY = Refused(403, "Only admins allowed to manage money can do this.")
HOSTS_MONEY = Refused(403, "Only uSync staff allowed to manage money can change this event's entry")
NOT_A_LISTED_BRACKET = Refused(404, "No listed LAN bracket has this id.")
HOST_PROFILE_ONLY = Refused(403, "Post events from a host profile.")
BRACKET_HOSTING_OFF = Refused(403, "Bracket hosting is turned off for this profile.")
SIGNED_UP_CANT_RUN_IT = Refused(
    409, "You're signed up to play in this event, so you can't be an admin of it."
)
ALREADY_HOSTED = Refused(409, "This event is already hosted on uSync.")
STAFF_BUILT_CANT_CONVERT = Refused(
    409, "uSync staff built this event's bracket, so it can't be converted to hosted."
)
OWN_LEAGUE_PARENT = Refused(
    403, "You own this league parent, so the league would become yours. Ask another staff member"
)
HOSTED_CANT_BE_CLAIMED = Refused(409, "uSync hosts this event now, so it can't be claimed.")
HOSTED_KEEPS_ITS_OWNER = Refused(409, "uSync hosts this event now, so its owner can't be removed.")
OWN_CLAIM = Refused(403, "This is your own claim. Ask another staff member to review it.")
ALREADY_RUNS_IT = Refused(409, "You already run this event.")
ALREADY_AN_ADMIN = Refused(409, "is already an admin.")
ALREADY_INVITED = Refused(409, "is already invited.")
SIGNED_UP_CANT_BE_INVITED = Refused(409, "is signed up to play in this event.")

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


def managers(default: Outcome, outcome: Outcome) -> dict[Role, Outcome]:
    """
    Those who can run the event get `outcome`: its owner, accepted event admins, and uSync staff
    (with or without money access).
    """

    return row(
        default,
        event_owner=outcome,
        accepted_event_admin=outcome,
        usync_staff=outcome,
        money_staff=outcome,
    )


def managing(listed: Outcome = ALLOWED) -> dict[EventKind, dict[Role, Outcome]]:
    """Managers may; everyone else gets 404. `listed` is what managers get on a listed bracket."""

    return {"hosted": managers(NOT_FOUND, ALLOWED), "listed": managers(NOT_FOUND, listed)}


def changing_its_hosts_money() -> dict[EventKind, dict[Role, Outcome]]:
    """managing, but of uSync staff only money staff may."""

    return {
        "hosted": managers(NOT_FOUND, ALLOWED) | {"usync_staff": HOSTS_MONEY},
        "listed": managers(NOT_FOUND, LISTED_BEST_OF_ONLY),
    }


def only_staff_change(owners_problem: str) -> dict[EventKind, dict[Role, Outcome]]:
    """A listed event's owner can edit it, but gets this problem on one of the form's fields."""

    return {"listed": OWNER_OR_STAFF | {"event_owner": Refused(422, owners_problem)}}


def staff_route(hosted: Refused | None = None) -> dict[EventKind, dict[Role, Outcome]]:
    """A uSync staff admin route: staff may; others 403. `hosted`: what staff get on one."""

    listed = row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED)
    if hosted is None:
        return {"listed": listed}
    return {"hosted": row(STAFF_ONLY, usync_staff=hosted, money_staff=hosted), "listed": listed}


def running_listed_bracket() -> dict[EventKind, dict[Role, Outcome]]:
    """Managers may, on a listed LAN's bracket; a hosted event has none, whoever asks."""

    return {"hosted": row(NOT_A_LISTED_BRACKET), "listed": managers(STAFF_ONLY, ALLOWED)}


OWNER_OR_STAFF = row(NOT_FOUND, event_owner=ALLOWED, usync_staff=ALLOWED, money_staff=ALLOWED)

PERMISSIONS: dict[str, dict[EventKind, dict[Role, Outcome]]] = {
    # ---- managing the event ----
    "edit_best_of": managing(),
    "edit_description": managing(listed=LISTED_BEST_OF_ONLY),
    # Its prize.
    "edit_other_details": changing_its_hosts_money(),
    # Opening them can take a guaranteed prize from the host's wallet.
    "open_sign_ups": changing_its_hosts_money(),
    # Of the whole event. A listed one's event admins only run its bracket.
    "change_images": {
        "hosted": managers(NOT_FOUND, ALLOWED),
        "listed": OWNER_OR_STAFF,
    },
    "change_images_of_unowned_event": {
        "hosted": managers(NOT_FOUND, ALLOWED) | {"event_owner": NOT_FOUND},
        "listed": row(NOT_FOUND, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    # A hosted event's details change with its bracket's settings.
    "edit_listed_event": {
        "hosted": managers(NOT_FOUND, HOSTED_NOT_LISTED),
        "listed": OWNER_OR_STAFF,
    },
    "move_listed_start": {"listed": OWNER_OR_STAFF},
    # Only staff can move the start of a listed event that has begun.
    "move_listed_start_once_started": {
        "listed": OWNER_OR_STAFF | {"event_owner": CANT_MOVE_START},
    },
    "set_past_listed_start": only_staff_change("This start time has already passed."),
    "verify_listed_event": only_staff_change(STAFFS_FIELD),
    "write_listed_search_text": only_staff_change(STAFFS_FIELD),
    "move_listed_lan_to_canada": only_staff_change("Pick a state, such as OH."),
    "move_league_between_parents": only_staff_change(STAFFS_FIELD),
    # Which moves its start.
    "move_to_another_timezone": {
        "hosted": managers(NOT_FOUND, ALLOWED),
        "listed": OWNER_OR_STAFF,
    },
    "move_to_another_timezone_once_started": {
        "hosted": managers(NOT_FOUND, HOSTED_START_PASSED)
        | {"usync_staff": ALLOWED, "money_staff": ALLOWED},
        "listed": OWNER_OR_STAFF | {"event_owner": CANT_MOVE_START},
    },
    "see_listed_details": staff_route(hosted=HOSTED_NOT_LISTED),
    "delay": managing(),
    # Only staff can move the start of a LAN that has already started.
    "delay_once_its_lan_started": {
        "listed": row(
            NOT_FOUND,
            event_owner=LAN_STARTED,
            accepted_event_admin=LAN_STARTED,
            usync_staff=ALLOWED,
            money_staff=ALLOWED,
        ),
    },
    "see_address": managing(),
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
        "hosted": managers(NOT_FOUND, ALLOWED),
        # The side-action refusal comes first, for everyone.
        "listed": row(SIDE_ACTIONS),
    },
    # A new event, from the world's owner's host profile: only its own account may use it.
    "post_hosted_event": {
        "hosted": row(HOST_PROFILE_ONLY, event_owner=ALLOWED),
        "listed": row(HOST_PROFILE_ONLY, event_owner=ALLOWED),
    },
    "post_hosted_event_from_venue_profile": {"hosted": row(HOST_PROFILE_ONLY)},
    "post_hosted_event_from_player_profile": {"hosted": row(HOST_PROFILE_ONLY)},
    "post_hosted_event_from_org_profile": {"hosted": row(HOST_PROFILE_ONLY)},
    "post_hosted_event_with_bracket_hosting_off": {
        "hosted": row(HOST_PROFILE_ONLY, event_owner=BRACKET_HOSTING_OFF),
    },
    # The same, for a listed event. Bracket hosting only matters for hosted ones.
    "post_listed_event": {
        "hosted": row(HOST_PROFILE_ONLY, event_owner=ALLOWED),
        "listed": row(HOST_PROFILE_ONLY, event_owner=ALLOWED),
    },
    "post_listed_event_from_venue_profile": {"hosted": row(HOST_PROFILE_ONLY)},
    "post_listed_event_from_player_profile": {"hosted": row(HOST_PROFILE_ONLY)},
    "post_listed_event_from_org_profile": {"hosted": row(HOST_PROFILE_ONLY)},
    "post_listed_event_with_bracket_hosting_off": {
        "hosted": row(HOST_PROFILE_ONLY, event_owner=ALLOWED),
    },
    # Not an event, so the world's doesn't matter.
    "manage_league_parent": {
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    # One with no owner, from no profile.
    "post_unowned_event": staff_route(),
    # A league under another host's League Parent. The world's event doesn't matter.
    "give_division_to_parents_owner": {
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "give_division_to_own_parent": {
        "hosted": row(STAFF_ONLY, usync_staff=OWN_LEAGUE_PARENT, money_staff=OWN_LEAGUE_PARENT),
    },
    "search_addresses_as_staff": staff_route(),
    "find_listed_events": staff_route(),
    "see_event_claims": staff_route(),
    # Another host's, on the world's event once nobody owns it.
    "approve_event_claim": staff_route(hosted=HOSTED_CANT_BE_CLAIMED),
    "approve_own_event_claim": {
        "listed": row(STAFF_ONLY, usync_staff=OWN_CLAIM, money_staff=OWN_CLAIM),
    },
    # Even on an event uSync hosts by now.
    "reject_event_claim": {
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
        "listed": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "reject_own_event_claim": {
        "listed": row(STAFF_ONLY, usync_staff=OWN_CLAIM, money_staff=OWN_CLAIM),
    },
    # Of a claim that made another host its owner.
    "undo_event_claim": staff_route(hosted=HOSTED_KEEPS_ITS_OWNER),
    "undo_own_event_claim": {
        "listed": row(STAFF_ONLY, usync_staff=OWN_CLAIM, money_staff=OWN_CLAIM),
    },
    # Once its owner has cancelled it, before it began.
    "delete_event": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "delete_event_by_event_id": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED, usync_staff=ALLOWED, money_staff=ALLOWED),
        "listed": row(NOT_FOUND, event_owner=ALLOWED, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "delete_event_before_cancelling_it": {
        "hosted": row(
            NOT_FOUND, event_owner=CANCEL_FIRST, usync_staff=ALLOWED, money_staff=ALLOWED
        ),
        "listed": row(
            NOT_FOUND, event_owner=CANCEL_FIRST, usync_staff=ALLOWED, money_staff=ALLOWED
        ),
    },
    # Of a listed LAN, DELETE /brackets/{id} only deletes the bracket.
    "delete_listed_bracket": {"listed": row(NOT_FOUND, event_owner=ALLOWED, money_staff=ALLOWED)},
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
    # The whole event, listed or hosted, through /events rather than its bracket.
    "cancel_event_by_event_id": {
        "hosted": row(NOT_FOUND, event_owner=ALLOWED),
        "listed": row(NOT_FOUND, event_owner=ALLOWED),
    },
    # Converting the world's own event: the hosted one already is, and the listed one has a
    # staff-built bracket.
    "convert_event": {
        "hosted": row(NOT_FOUND, event_owner=ALREADY_HOSTED),
        "listed": row(NOT_FOUND, event_owner=STAFF_BUILT_CANT_CONVERT),
    },
    # One that can convert, of the world's owner's.
    "convert_listed_tournament": {"hosted": row(NOT_FOUND, event_owner=ALLOWED)},
    # What the form starts with, for the same events: refused as converting them is.
    "see_conversion_form": {
        "hosted": row(NOT_FOUND, event_owner=ALREADY_HOSTED),
        "listed": row(NOT_FOUND, event_owner=STAFF_BUILT_CANT_CONVERT),
    },
    "see_conversion_form_of_listed_tournament": {"hosted": row(NOT_FOUND, event_owner=ALLOWED)},
    # Accepting the pending admin's invite.
    "accept_admin_invite": {
        "hosted": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
        "listed": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
    },
    "decline_admin_invite": {
        "hosted": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
        "listed": row(INVITE_NOT_FOUND, pending_event_admin=ALLOWED),
    },
    "accept_admin_invite_once_signed_up": {
        "hosted": row(INVITE_NOT_FOUND, pending_event_admin=SIGNED_UP_CANT_RUN_IT),
    },
    # The owner invites the role's account. The team's owner entered it, so is signed up.
    "be_invited_as_event_admin": {
        "hosted": row(
            ALLOWED,
            event_owner=ALREADY_RUNS_IT,
            accepted_event_admin=ALREADY_AN_ADMIN,
            pending_event_admin=ALREADY_INVITED,
            team_owner=SIGNED_UP_CANT_BE_INVITED,
            picked_player=SIGNED_UP_CANT_BE_INVITED,
        ),
        "listed": row(
            ALLOWED,
            event_owner=ALREADY_RUNS_IT,
            accepted_event_admin=ALREADY_AN_ADMIN,
            pending_event_admin=ALREADY_INVITED,
        ),
    },
    # ---- entering and playing (the team's entry) ----
    "register": {
        "hosted": row(
            TEAM_NOT_FOUND,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_ENTER,
            team_member=ONLY_TEAM_LEADS_ENTER,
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
            team_member=ONLY_TEAM_LEADS_ENTER,
        ),
        "listed": row(NO_ENTRY_FEE),
    },
    "set_roster": {
        "hosted": row(
            NOT_REGISTERED,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_PICK,
        ),
        "listed": row(NOT_REGISTERED),
    },
    "pull_out": {
        "hosted": row(
            NOT_REGISTERED,
            team_owner=ALLOWED,
            team_captain=ALLOWED,
            picked_player=ONLY_TEAM_LEADS_UNREGISTER,
        ),
        "listed": row(NOT_REGISTERED),
    },
    # In a solo event the picked player can pull their own entry out too.
    "pull_out_of_solo_event": {
        "hosted": row(
            NOT_REGISTERED, team_owner=ALLOWED, team_captain=ALLOWED, picked_player=ALLOWED
        ),
    },
    # The team is a side of r0m0; its owner, captain and team member aren't picked for it.
    "report_result": {
        "hosted": row(NOT_IN_MATCH, picked_player=ALLOWED),
        "listed": row(SIDE_ACTIONS),
    },
    "report_no_show": {
        "hosted": row(NOT_IN_MATCH, picked_player=ALLOWED),
        "listed": row(SIDE_ACTIONS),
    },
    "dispute_after_advancing": {
        "hosted": row(NOT_IN_MATCH, picked_player=ALLOWED),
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
            usync_staff=Shows(True, False),
            money_staff=Shows(True, False),
        ),
        "listed": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
            usync_staff=Shows(True, False),
            money_staff=Shows(True, False),
        ),
    },
    # Staff only have an event in a list when they're entered in it, so can't act on it (#326).
    "event_lists": {
        "hosted": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
        ),
        "listed": row(
            Shows(False, False),
            event_owner=Shows(True, True),
            accepted_event_admin=Shows(True, False),
        ),
    },
    "reconcile_listed_bracket_entrants": {
        "listed": managers(Reconciles(False), Reconciles(True)),
    },
    # ---- running a listed LAN's bracket, outside the admin routes (#352) ----
    "create_listed_bracket": {
        "listed": row(STAFF_ONLY, event_owner=ALLOWED, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "see_listed_bracket_entrants": running_listed_bracket(),
    "add_listed_bracket_entrant": running_listed_bracket(),
    "change_listed_bracket_entrant": running_listed_bracket(),
    "remove_listed_bracket_entrant": running_listed_bracket(),
    # A hosted event's host still can't.
    "reset_published_bracket": {
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
        "listed": managers(STAFF_ONLY, ALLOWED),
    },
    "preview_playoff": running_listed_bracket(),
    "check_playoff": running_listed_bracket(),
    "build_playoff": running_listed_bracket(),
    "reset_playoff": running_listed_bracket(),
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
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
        "listed": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    "staff_cancel_event_by_event_id": {
        "hosted": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
        "listed": row(STAFF_ONLY, usync_staff=ALLOWED, money_staff=ALLOWED),
    },
    # Entry fees paid into the hosted event, or a pass sold for the listed LAN.
    "staff_cancel_event_that_held_money": {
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


# The module's named actions walked by rows named otherwise: one request can check several
# actions, and one action can need several worlds. Every other action is walked by its own row.
ROWS_OF_ACTION: dict[str, tuple[str, ...]] = {
    "manage_event": ("event_page", "event_lists"),
    "act_as_event_owner": ("event_page", "event_lists"),
    "edit_details": (
        "edit_description",
        "edit_other_details",
        "change_images",
        "change_images_of_unowned_event",
    ),
    "change_hosts_money": ("edit_other_details", "open_sign_ups"),
    "edit_listed_details": ("change_images", "edit_listed_event"),
    "edit_any_listed_details": (
        "change_images",
        "change_images_of_unowned_event",
        "edit_listed_event",
        "move_listed_start_once_started",
        "move_to_another_timezone_once_started",
    ),
    "move_listed_start": (
        "move_listed_start",
        "move_listed_start_once_started",
        "move_to_another_timezone_once_started",
    ),
    "move_any_listed_start": (
        "move_listed_start",
        "move_listed_start_once_started",
        "move_to_another_timezone_once_started",
    ),
    "move_hosted_start": ("move_to_another_timezone", "move_to_another_timezone_once_started"),
    "move_any_hosted_start": ("move_to_another_timezone_once_started",),
    "delay_any_lan": ("delay", "delay_once_its_lan_started"),
    "post_hosted_event": (
        "post_hosted_event",
        "post_hosted_event_from_venue_profile",
        "post_hosted_event_from_player_profile",
        "post_hosted_event_from_org_profile",
        "post_hosted_event_with_bracket_hosting_off",
    ),
    "post_listed_event": (
        "post_listed_event",
        "post_listed_event_from_venue_profile",
        "post_listed_event_from_player_profile",
        "post_listed_event_from_org_profile",
        "post_listed_event_with_bracket_hosting_off",
    ),
    "remove_event_admin": ("remove_pending_event_admin", "remove_accepted_event_admin"),
    "step_down_as_event_admin": ("remove_pending_event_admin", "remove_accepted_event_admin"),
    "accept_admin_invite": ("accept_admin_invite", "accept_admin_invite_once_signed_up"),
    "be_invited_while_signed_up": ("be_invited_as_event_admin",),
    "side_action": (
        "join_match_chat",
        "report_result",
        "report_no_show",
        "dispute_after_advancing",
        "call_admin",
    ),
    "approve_event_claim": ("approve_event_claim", "approve_own_event_claim"),
    "reject_event_claim": ("reject_event_claim", "reject_own_event_claim"),
    "undo_event_claim": ("undo_event_claim", "undo_own_event_claim"),
    "give_division_to_parents_owner": (
        "give_division_to_parents_owner",
        "give_division_to_own_parent",
    ),
    "sign_up_to_play": ("register_own_team",),
    "be_published_playing": ("publish_with_them_playing",),
    "create_listed_bracket": ("create_listed_bracket", "staff_create_listed_bracket"),
    "see_listed_bracket_entrants": ("see_listed_bracket_entrants", "staff_list_entrants"),
    "add_listed_bracket_entrant": ("add_listed_bracket_entrant", "staff_add_entrant"),
    "change_listed_bracket_entrant": ("change_listed_bracket_entrant", "staff_change_entrant"),
    "remove_listed_bracket_entrant": ("remove_listed_bracket_entrant", "staff_remove_entrant"),
    "reset_published_bracket": ("reset_published_bracket", "staff_reset_bracket"),
    "preview_playoff": ("preview_playoff", "staff_preview_playoff"),
    "check_playoff": ("check_playoff", "staff_check_playoff"),
    "build_playoff": ("build_playoff", "staff_build_playoff"),
    "reset_playoff": ("reset_playoff", "staff_reset_playoff"),
    "delete_event": ("delete_event", "delete_event_by_event_id"),
    "delete_any_event": ("delete_event_before_cancelling_it",),
    "cancel_event": ("cancel_event", "cancel_event_by_event_id"),
    "convert_event": (
        "convert_event",
        "convert_listed_tournament",
        "see_conversion_form",
        "see_conversion_form_of_listed_tournament",
    ),
    "cancel_any_event": ("staff_cancel_event", "staff_cancel_event_by_event_id"),
    "cancel_event_that_held_money": ("staff_cancel_event_that_held_money",),
}


def test_every_named_action_in_the_permissions_module_has_a_rule():
    assert set(event_permissions.RULES) == set(get_args(event_permissions.Action))


@pytest.mark.parametrize("action", get_args(event_permissions.Action))
def test_every_named_action_in_the_permissions_module_has_a_row(action: str):
    assert set(ROWS_OF_ACTION.get(action, (action,))) <= set(PERMISSIONS)


def test_every_action_has_a_row_for_every_role():
    assert set(PERMISSIONS) == set(ACTIONS)
    for action, kinds in PERMISSIONS.items():
        assert set(kinds) <= set(EVENT_KINDS), action
        for kind, outcomes in kinds.items():
            assert set(outcomes) == set(ROLES), (action, kind)


@pytest.mark.parametrize(("action", "kind", "role"), CASES)
async def test_who_may_act_on_an_event(
    client: httpx.AsyncClient,
    fake_realtime: None,
    fake_stripe: FakeStripe,
    action: str,
    kind: EventKind,
    role: Role,
):
    expected = PERMISSIONS[action][kind][role]

    observed = await act(client, fake_stripe, action, kind, role)

    assert matches(expected, observed), f"expected {expected}, got {observed}"


# ---- staff who are entered in the event ----------------------------------------------
# Worked out from the table, so a row that lets staff do more bars entered staff without its own.

ENTERED_STAFF_ROLES = (
    EnteredStaff("usync_staff", "picked_player"),
    EnteredStaff("usync_staff", "team_owner"),
    EnteredStaff("usync_staff", "team_captain"),
    EnteredStaff("money_staff", "picked_player"),
)


def staff_can_more_than_strangers(action: str, kind: EventKind, role: StaffRole) -> bool:
    outcomes = PERMISSIONS[action][kind]
    return outcomes[role] != outcomes["stranger"]


def entered_staff_outcome(action: str, kind: EventKind, staff: EnteredStaff) -> Outcome:
    outcomes = PERMISSIONS[action][kind]
    if action in (
        "create_listed_bracket",
        "staff_create_listed_bracket",
        "post_unowned_event",
        "give_division_to_parents_owner",
        "give_division_to_own_parent",
        "manage_league_parent",
        "search_addresses_as_staff",
        "find_listed_events",
        "see_event_claims",
        "move_league_between_parents",
    ):
        # Of another LAN, a new event, a league, or no event at all, so not one they're entered in.
        return outcomes[staff.role]
    if outcomes[staff.role] == NOT_A_LISTED_BRACKET:
        # The route has no such event, whoever asks.
        return NOT_A_LISTED_BRACKET
    if isinstance(outcomes[staff.role], Shows | Reconciles):
        # A view isn't refused: it shows them what it shows any player.
        return outcomes[staff.entered_as]
    return ENTERED_STAFF


@pytest.mark.parametrize(
    ("action", "kind", "staff"),
    [
        pytest.param(action, kind, staff, id=f"{action}-{kind}-{staff}")
        for action, kinds in PERMISSIONS.items()
        for kind in kinds
        for staff in ENTERED_STAFF_ROLES
        if staff_can_more_than_strangers(action, kind, staff.role)
    ],
)
async def test_staff_cant_act_as_staff_on_an_event_theyre_entered_in(
    client: httpx.AsyncClient,
    fake_realtime: None,
    fake_stripe: FakeStripe,
    action: str,
    kind: EventKind,
    staff: EnteredStaff,
):
    expected = entered_staff_outcome(action, kind, staff)

    observed = await act(client, fake_stripe, action, kind, staff)

    assert matches(expected, observed), f"expected {expected}, got {observed}"


@pytest.mark.parametrize(
    ("action", "staff"),
    [
        pytest.param(action, staff, id=f"{action}-{staff}")
        for action, kinds in PERMISSIONS.items()
        for staff in ENTERED_STAFF_ROLES
        if "hosted" in kinds
        and kinds["hosted"][staff.entered_as] == ALLOWED
        and kinds["hosted"]["stranger"] != ALLOWED
    ],
)
async def test_staff_can_do_what_any_player_can_on_an_event_theyre_entered_in(
    client: httpx.AsyncClient,
    fake_realtime: None,
    fake_stripe: FakeStripe,
    action: str,
    staff: EnteredStaff,
):
    assert await act(client, fake_stripe, action, "hosted", staff) == ALLOWED
