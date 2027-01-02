import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from typing import Literal, NamedTuple, NoReturn

from sqlalchemy import ColumnElement, Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict, DomainError, Invalid, NotAllowed, NotFound
from app.models.admin import Admins
from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEventAdmins,
    BracketEvents,
    BracketMatches,
    Brackets,
)
from app.models.chat import ChatMembers, MatchChats
from app.models.host_data import Events
from app.models.teams import TeamMembers, Teams
from app.models.users import Profiles, ProfileType
from app.services import event_lifecycle as lifecycle
from app.services.bracket_access import event_by_public_id, is_listed_lan_bracket
from app.services.entries import entries_of, entry_accounts, my_team_roles, player_accounts
from app.services.event_actions import Action
from app.services.event_identity import (
    EventAndBracket,
    facts_of,
    find_event,
    lock_event,
    lock_events,
)
from app.services.event_occasions import HostingOccasion
from app.services.naming import account_profile_ids
from app.services.stage_names import Stage

# Who may do what to an event lives only here (ADR backend-0007), so a rule is read, changed and
# tested in one place instead of being re-derived by each service. Services load the event and
# require a named action through this module's entry points; they never look at an actor's roles.
#
# The event owner, not the profile shown as host, can't play and funds the guarantee: an owned
# event can only show one of its owner's profiles, while an unowned one may show anyone's, and that
# must not hand a stranger the owner's powers.
#
# Refusals keep the status code each action has always had (404 hides an event from those who
# can't run it; 403 and 409 tell an entrant why), so moving a check here never changes the API.
#
# require_admin (app/core/dependencies.py) stays a coarse gate on the admin routes: "is this request
# from uSync staff?" plus the audit log. It never gains per-event logic; that belongs here.

# Entrant roles are held on one team, entry or match chat rather than on the event, because an
# account can captain one entrant and only play for another in the same event.
EntrantRole = Literal[
    "team_owner", "team_captain", "team_member", "picked_player", "chat_player", "chat_admin"
]

# invitee is held on one admin invite (pending or accepted), not the event: an account may hold
# invites for several of its profiles, and only the one named may answer it or step down from it.
Role = Literal[
    "event_owner",
    "event_admin",
    "pending_event_admin",
    "invitee",
    # Held on one Event Claim: it's the account's own.
    "claimant",
    # Held on a league that joins a League Parent: the account owns the parent.
    "league_parent_owner",
    # Plays for an entry or entered one: such an account can't also help run the event.
    "signed_up",
    "usync_staff",
    # Held beside usync_staff on an event they're entered in, where it takes their staff powers away.
    "entered_staff",
    # Posting an event, before it exists: the account's own host profile.
    "hosting_profile_owner",
    # Posting from a profile with bracket hosting off.
    "without_bracket_hosting",
    EntrantRole,
]

# Players and orgs don't host: an event is posted from a profile made for running events. Venues
# can't host for now.
HOSTING_PROFILE_TYPES: frozenset[ProfileType] = frozenset({"host"})

# Money access is a capability of staff rather than a role, so rules name it on its own.
Who = Literal[Role, "money_staff", "anyone"]


class Refusal(NamedTuple):
    error: type[DomainError]
    message: str


@dataclass(frozen=True)
class Rule:
    """
    Who may do an action, and what everyone else gets.
    Rules that allow uSync staff don't bar those entered in the event: _refusal does, for all of them.

    ::param who may do it on any event
    ::param refusal raised for everyone else
    ::param also_on_listed may also do it on a listed LAN's bracket
    ::param listed_refusal the action doesn't apply to a listed LAN's bracket, or to a listed LAN
        that has one: raised there even for those `who` allows (others still get `refusal`)
    ::param untied_refusal raised instead of `refusal` for those holding none of `tied`
    ::param tied who gets `refusal` rather than `untied_refusal` (those `who` allows aside)
    ::param barred refused even if `who` allows them
    ::param barred_refusal raised for `barred` instead of `refusal`
    """

    who: frozenset[Who]
    refusal: Refusal
    also_on_listed: frozenset[Who] = frozenset()
    listed_refusal: Refusal | None = None
    untied_refusal: Refusal | None = None
    tied: frozenset[Who] = frozenset()
    barred: frozenset[Who] = frozenset()
    barred_refusal: Refusal | None = None


@dataclass(frozen=True)
class Actor:
    """
    The signed in account (None when signed out) acting on one event, and its roles on it.
    """

    account_id: str | None
    roles: frozenset[Role]
    money_access: bool
    on_listed_lan_bracket: bool

    def holds(self, who: Who) -> bool:
        if who == "money_staff":
            return "usync_staff" in self.roles and self.money_access
        if who == "anyone":
            return True
        return who in self.roles


EVENT_NOT_FOUND = Refusal(NotFound, "Event not found.")
ADMIN_NOT_FOUND = Refusal(NotFound, "Admin not found.")
INVITE_NOT_FOUND = Refusal(NotFound, "Invite not found.")

MANAGERS: frozenset[Who] = frozenset({"event_owner", "event_admin"})
STAFF: frozenset[Who] = frozenset({"usync_staff"})
OWNER: frozenset[Who] = frozenset({"event_owner"})
MONEY_STAFF: frozenset[Who] = frozenset({"money_staff"})
STAFF_POWERS: frozenset[Who] = STAFF | MONEY_STAFF
ANYONE: frozenset[Who] = frozenset({"anyone"})
INVITEE: frozenset[Who] = frozenset({"invitee"})
# Pending admins are included: an invite already makes them part of running the event.
RUNS_THE_EVENT: frozenset[Who] = frozenset({"event_owner", "event_admin", "pending_event_admin"})
SIGNED_UP: frozenset[Who] = frozenset({"signed_up"})
HOSTING_PROFILE_OWNER: frozenset[Who] = frozenset({"hosting_profile_owner"})
# Worded by what the account is doing (event_occasions).
HOST_PROFILE_ONLY = Refusal(NotAllowed, "{host_profile_only}")


TEAM_OWNER_OR_CAPTAIN: frozenset[Who] = frozenset({"team_owner", "team_captain"})
NOT_IN_MATCH = Refusal(NotAllowed, "Only a player in this match can do that.")
NOT_REGISTERED = Refusal(NotFound, "You're not registered.")


def _entering() -> Rule:
    """A team member learns why they can't; anyone else gets 404, so the team stays hidden."""

    return Rule(
        TEAM_OWNER_OR_CAPTAIN,
        Refusal(NotAllowed, "Only the team's owner or a captain can enter it."),
        untied_refusal=Refusal(NotFound, "Team not found."),
        tied=frozenset({"team_member"}),
    )


def _pulling_out(who: frozenset[Who]) -> Rule:
    return Rule(
        who,
        Refusal(NotAllowed, "Only the team's owner or a captain can unregister it."),
        untied_refusal=NOT_REGISTERED,
        tied=frozenset({"picked_player"}),
    )


def _cant_play(message: str) -> Rule:
    """
    Anyone may play but those running the event. `message` may name the player as {name}.
    """

    return Rule(ANYONE, Refusal(Conflict, message), barred=RUNS_THE_EVENT)


SIDE_ACTIONS = Refusal(
    NotAllowed,
    "uSync staff enter this bracket's results, so teams can't report, dispute or chat here.",
)

PICKED_PLAYER: frozenset[Who] = frozenset({"picked_player"})
ENTRANT_RULES: dict[Action, Rule] = {
    "side_action": Rule(ANYONE, SIDE_ACTIONS, listed_refusal=SIDE_ACTIONS),
    "register": _entering(),
    "request_auto_pay": _entering(),
    "set_roster": Rule(
        TEAM_OWNER_OR_CAPTAIN,
        Refusal(NotAllowed, "Only the team's owner or a captain can pick its players."),
        untied_refusal=NOT_REGISTERED,
        tied=frozenset({"picked_player"}),
    ),
    "pull_out": _pulling_out(TEAM_OWNER_OR_CAPTAIN),
    "pull_out_of_solo_event": _pulling_out(TEAM_OWNER_OR_CAPTAIN | PICKED_PLAYER),
    "report_result": Rule(PICKED_PLAYER, NOT_IN_MATCH),
    "report_no_show": Rule(PICKED_PLAYER, NOT_IN_MATCH),
    "dispute_after_advancing": Rule(PICKED_PLAYER, NOT_IN_MATCH),
    # A manager who joined the chat is a member too, but calling an admin would be calling
    # themselves.
    "call_admin": Rule(
        frozenset({"chat_player"}),
        Refusal(NotAllowed, "Only the players in this match can call an admin."),
        untied_refusal=Refusal(NotAllowed, "You're not in this chat."),
        tied=frozenset({"chat_admin"}),
    ),
    "sign_up_to_play": _cant_play("You're helping run this event, so you can't sign up for it."),
    "be_picked_to_play": _cant_play("{name} is helping run this event, so they can't play in it."),
    "be_published_playing": _cant_play(
        "{name} has a player who's running this event. Hosts and admins can't play in it."
    ),
}

# Matches what require_admin answers everyone but staff, so the refusal reads the same either way.
STAFF_ONLY = Refusal(NotAllowed, "Admins only")
# For one field of a form its owner fills in too, reported with the form's other problems.
STAFFS_FIELD = Refusal(Invalid, "Only uSync staff can change this.")
# Staff can play, but would be ruling on their own matches, or refunding their own entry fee.
ENTERED_STAFF = Refusal(
    NotAllowed,
    "You're entered in this event, so you can't act on it as uSync staff. Ask another staff member "
    "to do it.",
)


LISTED_BEST_OF_ONLY = Refusal(
    Conflict,
    "A listed LAN's bracket only lets uSync staff change its best of. Its sign-ups and money are "
    "the listed LAN's passes.",
)


def _managing(listed_refusal: Refusal | None = None) -> Rule:
    """
    uSync staff can too, so players can finish an event whose host disappeared. Everyone else gets
    404, so it doesn't show the event exists.
    """

    return Rule(MANAGERS | STAFF, EVENT_NOT_FOUND, listed_refusal=listed_refusal)


def _reviewing_claim() -> Rule:
    """Any uSync staff, as it moves no money, but never on their own claim."""

    return Rule(
        STAFF,
        STAFF_ONLY,
        barred=frozenset({"claimant"}),
        barred_refusal=Refusal(
            NotAllowed, "This is your own claim. Ask another staff member to review it."
        ),
    )


def _running_listed_bracket() -> Rule:
    """Whoever runs a listed LAN runs its bracket; of a hosted event, it stays staff's."""

    return Rule(STAFF, STAFF_ONLY, also_on_listed=MANAGERS)


RULES: dict[Action, Rule] = {
    "manage_event": _managing(),
    "act_as_event_owner": Rule(OWNER, EVENT_NOT_FOUND),
    "see_address": _managing(),
    "reconcile_listed_bracket_entrants": Rule(frozenset(), STAFF_ONLY, MANAGERS | STAFF),
    "edit_best_of": _managing(),
    "edit_details": _managing(LISTED_BEST_OF_ONLY),
    "change_hosts_money": Rule(
        MANAGERS | MONEY_STAFF,
        Refusal(
            NotAllowed,
            "Only uSync staff allowed to manage money can change this event's entry fee and prize "
            "or open its sign-ups.",
        ),
        listed_refusal=LISTED_BEST_OF_ONLY,
    ),
    # Not its event admins': a listed LAN's run its bracket, not its listing.
    "edit_listed_details": Rule(OWNER, EVENT_NOT_FOUND),
    "edit_any_listed_details": Rule(STAFF, EVENT_NOT_FOUND),
    "move_listed_start": Rule(OWNER, EVENT_NOT_FOUND),
    "move_any_listed_start": Rule(STAFF, EVENT_NOT_FOUND),
    # Its owner is told which start has passed instead: a time, a day or last season's.
    "set_past_listed_start": Rule(
        STAFF, Refusal(Invalid, "Only uSync staff can set a start that has passed.")
    ),
    "verify_listed_event": Rule(STAFF, STAFFS_FIELD),
    "write_listed_search_text": Rule(STAFF, STAFFS_FIELD),
    "move_league_between_parents": Rule(STAFF, STAFFS_FIELD),
    # As the form's own type refuses a province.
    "move_listed_lan_to_canada": Rule(STAFF, Refusal(Invalid, "Pick a state, such as OH.")),
    "move_hosted_start": _managing(),
    "move_any_hosted_start": Rule(STAFF, EVENT_NOT_FOUND),
    "see_listed_details": Rule(STAFF, STAFF_ONLY),
    "delay": _managing(),
    # Staff delay hosted events as their event admins do (delay).
    "delay_any_lan": Rule(frozenset(), EVENT_NOT_FOUND, STAFF),
    "remove_entrant": _managing(
        Refusal(Conflict, "Change a listed LAN bracket's entrants from its staff pass page.")
    ),
    "save_draft": _managing(),
    "publish": _managing(),
    "reset_draft": _managing(),
    "rule_on_match": _managing(),
    "see_decisions": _managing(),
    "revert_ruling": _managing(),
    "see_issue_queue": _managing(),
    "claim_issue": _managing(),
    "dismiss_issue": _managing(),
    "join_match_chat": _managing(),
    # The whole event. Staff delete through the same route as owners (deleting).
    "delete_event": Rule(
        OWNER,
        EVENT_NOT_FOUND,
    ),
    "delete_any_event": Rule(STAFF, EVENT_NOT_FOUND),
    # Its owner even if staff built it, but not its event admins: its results go with it.
    "delete_listed_bracket": Rule(frozenset(), EVENT_NOT_FOUND, OWNER | MONEY_STAFF),
    # Money staff on a listed LAN's bracket too, as it may have no owner.
    "invite_event_admin": Rule(OWNER, EVENT_NOT_FOUND, MONEY_STAFF),
    "remove_event_admin": Rule(OWNER, ADMIN_NOT_FOUND, MONEY_STAFF),
    "step_down_as_event_admin": Rule(INVITEE, ADMIN_NOT_FOUND),
    "accept_admin_invite": Rule(
        INVITEE,
        INVITE_NOT_FOUND,
        barred=SIGNED_UP,
        barred_refusal=Refusal(
            Conflict,
            "You're signed up to play in this event, so you can't be an admin of it. Withdraw "
            "first.",
        ),
    ),
    "decline_admin_invite": Rule(INVITEE, INVITE_NOT_FOUND),
    "be_invited_as_event_admin": Rule(
        ANYONE, Refusal(Conflict, "You already run this event."), barred=OWNER
    ),
    "be_invited_while_signed_up": Rule(
        ANYONE,
        Refusal(
            Conflict,
            "{name} is signed up to play in this event. They need to withdraw before you can "
            "invite them as an admin.",
        ),
        barred=SIGNED_UP,
    ),
    # Staff cancel through their own route, which refunds and audit logs as staff.
    "cancel_event": Rule(OWNER, EVENT_NOT_FOUND),
    # Not staff: whether uSync runs an event is its host's choice.
    "convert_event": Rule(OWNER, EVENT_NOT_FOUND),
    "post_listed_event": Rule(HOSTING_PROFILE_OWNER, HOST_PROFILE_ONLY),
    "post_hosted_event": Rule(
        HOSTING_PROFILE_OWNER,
        HOST_PROFILE_ONLY,
        barred=frozenset({"without_bracket_hosting"}),
        barred_refusal=Refusal(NotAllowed, "Bracket hosting is turned off for this profile."),
    ),
    "manage_league_parent": Rule(STAFF, STAFF_ONLY),
    "post_unowned_event": Rule(STAFF, STAFF_ONLY),
    # Like reviewing their own claim, it would let staff give themselves an event.
    "give_division_to_parents_owner": Rule(
        STAFF,
        STAFF_ONLY,
        barred=frozenset({"league_parent_owner"}),
        barred_refusal=Refusal(
            NotAllowed,
            "You own this league parent, so the league would become yours. Ask another staff member "
            "to add it.",
        ),
    ),
    "search_addresses_as_staff": Rule(STAFF, STAFF_ONLY),
    "find_listed_events": Rule(STAFF, STAFF_ONLY),
    "see_event_claims": Rule(STAFF, STAFF_ONLY),
    "approve_event_claim": _reviewing_claim(),
    "reject_event_claim": _reviewing_claim(),
    "undo_event_claim": _reviewing_claim(),
    **ENTRANT_RULES,
    "create_listed_bracket": Rule(OWNER | STAFF, STAFF_ONLY),
    "see_listed_bracket_entrants": _running_listed_bracket(),
    "add_listed_bracket_entrant": _running_listed_bracket(),
    "change_listed_bracket_entrant": _running_listed_bracket(),
    "remove_listed_bracket_entrant": _running_listed_bracket(),
    "reset_published_bracket": _running_listed_bracket(),
    "preview_playoff": _running_listed_bracket(),
    "check_playoff": _running_listed_bracket(),
    "build_playoff": _running_listed_bracket(),
    "reset_playoff": _running_listed_bracket(),
    "cancel_any_event": Rule(STAFF, STAFF_ONLY),
    "cancel_event_that_held_money": Rule(
        MONEY_STAFF, Refusal(NotAllowed, "Only admins allowed to manage money can do this.")
    ),
}


def _allowed_as(actor: Actor, action: Action) -> set[Who]:
    """What the actor is that the action's rule allows, whether or not it bars them too."""

    rule = RULES[action]
    allowed = rule.who | rule.also_on_listed if actor.on_listed_lan_bracket else rule.who
    return {who for who in allowed if actor.holds(who)}


def only_as_staff(actor: Actor, action: Action) -> bool:
    """
    Whether the actor may do the action only because it's uSync staff, so not if it owns or helps
    run the event and may do it anyway. Call it once the action is allowed.
    """

    return _allowed_as(actor, action) <= STAFF_POWERS


def _refusal(actor: Actor, action: Action) -> Refusal | None:
    """
    The refusal the actor gets for the action, or None if it may do it. Staff entered in the event
    are refused whatever only being staff allows them, so no rule has to bar them itself.
    """

    rule = RULES[action]
    allowed_as = _allowed_as(actor, action)
    if not allowed_as:
        if rule.untied_refusal is not None and not any(actor.holds(who) for who in rule.tied):
            return rule.untied_refusal
        return rule.refusal
    if actor.holds("entered_staff") and only_as_staff(actor, action):
        return ENTERED_STAFF
    if any(actor.holds(who) for who in rule.barred):
        return rule.barred_refusal or rule.refusal
    return rule.listed_refusal if actor.on_listed_lan_bracket else None


def _raise(refusal: Refusal, name: str = "", host_profile_only: str = "") -> NoReturn:
    message = refusal.message.format(name=name, host_profile_only=host_profile_only)
    raise refusal.error(message)


def can(actor: Actor, action: Action) -> bool:
    return _refusal(actor, action) is None


def why_refused(actor: Actor, action: Action) -> str | None:
    """
    What the action's refusal says, for a form that reports it on one of its fields. None if the
    actor may do it.
    """

    refusal = _refusal(actor, action)
    return refusal.message if refusal is not None else None


def require(actor: Actor, action: Action) -> None:
    """Raises the action's refusal (a DomainError) unless the actor may do it."""

    refusal = _refusal(actor, action)
    if refusal is not None:
        _raise(refusal)


def _refuse_unrelated(actor: Actor | None, action: Action) -> NoReturn:
    """
    Refuses an actor with no role on what the action is for (no such team, entry, chat or
    invite), or with no event to have an actor on.
    """

    refusal = (_refusal(actor, action) if actor else None) or RULES[action].refusal
    _raise(refusal)


# ---- the actor --------------------------------------------------------------------------


async def actor_for(user_id: str | None, event: BracketEvents, db: AsyncSession) -> Actor:
    """The signed in account acting on the event."""

    return (await actors_for(user_id, [event], db))[event.id]


async def actors_for(
    user_id: str | None, events: Sequence[BracketEvents], db: AsyncSession
) -> dict[uuid.UUID, Actor]:
    """
    actor_for for many events (a list page), with one lookup each for staff, the events staff are
    entered in, and event admins.
    """

    staff_roles, money_access = await _staff(user_id, db)
    entered: set[uuid.UUID] = set()
    admin_roles: dict[uuid.UUID, set[Role]] = {}
    if user_id is not None:
        if staff_roles:
            entered = await _entered_events(user_id, events, db)
        mine = _profiles_of(user_id)
        for event_id, status in (
            await db.execute(
                select(BracketEventAdmins.event_id, BracketEventAdmins.status)
                .where(BracketEventAdmins.profile_id.in_(mine))
                .where(BracketEventAdmins.event_id.in_([event.id for event in events]))
            )
        ).tuples():
            admin_roles.setdefault(event_id, set()).add(_ADMIN_ROLES[status])
    actors: dict[uuid.UUID, Actor] = {}
    for event in events:
        entered_roles: frozenset[Role] = frozenset({"entered_staff"} if event.id in entered else ())
        actors[event.id] = Actor(
            account_id=user_id,
            roles=frozenset(
                _owner_roles(user_id, event.event)
                | admin_roles.get(event.id, set())
                | staff_roles
                | entered_roles
            ),
            money_access=money_access,
            on_listed_lan_bracket=is_listed_lan_bracket(event),
        )
    return actors


async def _entered_events(
    user_id: str, events: Sequence[BracketEvents], db: AsyncSession
) -> set[uuid.UUID]:
    """Those of the events the account is entered in."""

    return set(
        await db.scalars(
            select(BracketEntries.event_id)
            .where(BracketEntries.event_id.in_([event.id for event in events]))
            .where(await entered_by_clause(user_id, db))
        )
    )


def _owner_roles(user_id: str | None, event: Events) -> frozenset[Role]:
    return frozenset({"event_owner"} if owns_event(user_id, event) else ())


_ADMIN_ROLES: dict[str, Role] = {"accepted": "event_admin", "pending": "pending_event_admin"}


async def _staff(user_id: str | None, db: AsyncSession) -> tuple[frozenset[Role], bool]:
    """The account's staff role (if it's uSync staff) and whether it has money access."""

    if user_id is None:
        return frozenset(), False
    money_access = await db.scalar(
        select(Admins.can_manage_money).where(Admins.user_id == uuid.UUID(user_id))
    )
    if money_access is None:
        return frozenset(), False
    return frozenset({"usync_staff"}), money_access


@dataclass(frozen=True)
class ActingOn:
    """
    The event, the signed in account acting on it, and its bracket, once both who
    (event_permissions) and when (event_lifecycle) allow the action.

    ::param action the one that was allowed: a side action's own, not side_action
    ::param bracket None before a seeding is saved
    ::param no_op the stage allows the action, but it changes nothing there
    """

    event: BracketEvents
    actor: Actor
    action: Action
    bracket: Brackets | None
    stage: Stage
    no_op: bool


def _acts_as_staff(actor: Actor, as_staff: Action, as_itself: Action) -> bool:
    """
    Which of two actions for the same thing the actor does: the staff one if it may, even if it
    also runs the event. Staff entered in the event do it as themselves if they run it, else get the
    staff one's refusal, which says why.
    """

    refusal = _refusal(actor, as_staff)
    return refusal is None or (refusal is ENTERED_STAFF and not can(actor, as_itself))


def delaying(actor: Actor, event: BracketEvents) -> Action:
    """
    Which action an account delays an event by. Staff who run the LAN do it as themselves until it
    has started, when only staff can.
    """

    runs_it = can(actor, "delay") and not only_as_staff(actor, "delay")
    not_started = (
        is_listed_lan_bracket(event) and lifecycle.listed_stage_of(event.event) == "upcoming"
    )
    if runs_it and not_started:
        return "delay"
    return "delay_any_lan" if _acts_as_staff(actor, "delay_any_lan", "delay") else "delay"


async def event_for_action(
    user_id: str | None,
    public_id: str,
    action: Action | Callable[[Actor, BracketEvents], Action],
    db: AsyncSession,
    *,
    lock: bool = False,
    when: Action | None = None,
) -> ActingOn:
    """
    The event, its bracket (both row-locked when lock = True) and the signed in account acting on
    it, once it may do the action: who, then when. An unknown event is refused first.

    ::param action the action, or how to pick it from the actor and event (delaying)
    ::param when the action whose stage rule applies, if not `action`: a side action names the
        side's own action
    """

    event = await event_by_public_id(public_id, db, lock=lock)
    actor = await actor_for(user_id, event, db)
    chosen = action(actor, event) if callable(action) else action
    return await require_on_bracket(actor, event, chosen, db, lock=lock, when=when)


async def require_on_bracket(
    actor: Actor,
    event: BracketEvents,
    action: Action,
    db: AsyncSession,
    *,
    lock: bool,
    when: Action | None = None,
) -> ActingOn:
    """
    event_for_action, for an event and actor already loaded: who, then when.

    ::param lock row-lock the bracket, as the caller has the event
    """

    require(actor, action)
    return await _acting_on(event, actor, when or action, db, lock=lock)


@dataclass(frozen=True)
class ActingOnWhole:
    """
    ActingOn for an action on a whole event, listed or hosted, rather than on its bracket.

    ::param action the one that was allowed, for a caller that let it be picked
    ::param no_op the stage allows the action, but it changes nothing there
    """

    target: EventAndBracket
    actor: Actor
    action: lifecycle.WholeEventAction
    no_op: bool

    @property
    def only_as_staff(self) -> bool:
        return only_as_staff(self.actor, self.action)


def deleting(actor: Actor) -> lifecycle.WholeEventAction:
    """Which action an account deletes an event by."""

    as_staff = _acts_as_staff(actor, "delete_any_event", "delete_event")
    return "delete_any_event" if as_staff else "delete_event"


def editing_details(actor: Actor, target: EventAndBracket) -> lifecycle.WholeEventAction:
    """Which action an account changes the whole event's details by, its images and address included."""

    if target.event.hosting != "listed":
        return "edit_details"
    as_staff = _acts_as_staff(actor, "edit_any_listed_details", "edit_listed_details")
    return "edit_any_listed_details" if as_staff else "edit_listed_details"


def editing_own_details(actor: Actor, target: EventAndBracket) -> lifecycle.WholeEventAction:
    """
    editing_details, for the owner of a listed event alone: anyone else gets a Not Found, uSync
    staff included.
    """

    if target.event.hosting == "listed" and can(actor, "edit_listed_details"):
        return editing_details(actor, target)
    return "edit_listed_details"


async def require_moving_start(acting: ActingOnWhole, db: AsyncSession) -> bool:
    """
    For an edit of the whole event or creating its bracket, already allowed, that moves a LAN to
    another timezone, or changes when it starts: whether the account may still move its start. Lock
    the event before moving it, or the answer can be out of date by then.

    ::return whether the event has begun already, which only uSync staff get past
    """

    moving: dict[lifecycle.WholeEventAction, lifecycle.WholeEventAction] = {
        # Staff who run the event themselves are its host here, as in the rest of the edit.
        "edit_details": "move_any_hosted_start" if acting.only_as_staff else "move_hosted_start",
        "edit_listed_details": "move_listed_start",
        "edit_any_listed_details": "move_any_listed_start",
        "create_listed_bracket": "move_any_listed_start"
        if _acts_as_staff(acting.actor, "move_any_listed_start", "move_listed_start")
        else "move_listed_start",
    }
    await require_on_whole(acting.actor, acting.target, moving[acting.action], db, lock=True)
    return await lifecycle.has_begun(acting.target, db)


async def whole_event_for_action(
    user_id: str,
    event_id: str,
    action: lifecycle.WholeEventAction
    | Callable[[Actor, EventAndBracket], lifecycle.WholeEventAction],
    db: AsyncSession,
    *,
    lock: bool = True,
) -> ActingOnWhole:
    """
    event_for_action for an action on a whole event. A listed event's own stage decides when, even
    if it has a staff-built bracket.

    ::param event_id the event's own id, or its bracket's public id
    ::param action the action, or how to pick it from the actor and event (editing_details)
    ::param lock row-lock the event. Without it, whatever this allowed can be over by the time a
        change is saved, so call it again with the lock before changing anything
    """

    if lock:
        target, actor = await locked_whole_event(user_id, event_id, db)
    else:
        found = await find_event(event_id, db)
        if found is None:
            _raise(EVENT_NOT_FOUND)
        target, actor = found, await actor_on_whole(user_id, found, db)
    chosen = action(actor, target) if callable(action) else action
    return await require_on_whole(actor, target, chosen, db, lock=lock)


async def locked_whole_event(
    user_id: str, event_id: str, db: AsyncSession, *, by_listed_bracket: bool = True
) -> tuple[EventAndBracket, Actor]:
    """
    The whole event, row-locked, and the signed in account acting on it. Not Found for an unknown
    event. The caller still has to require an action (require_on_whole).

    ::param event_id the event's own id, or its bracket's public id
    ::param by_listed_bracket whether a listed LAN is also found by its bracket's public id
    """

    target = await lock_event(event_id, db, by_listed_bracket=by_listed_bracket)
    if target is None:
        _raise(EVENT_NOT_FOUND)
    return target, await actor_on_whole(user_id, target, db)


async def actor_on_whole(user_id: str, target: EventAndBracket, db: AsyncSession) -> Actor:
    """actor_for, for an event with or without a bracket."""

    return (await actors_on_whole(user_id, [target], db))[target.event.id]


async def actors_on_whole(
    user_id: str, targets: Collection[EventAndBracket], db: AsyncSession
) -> dict[uuid.UUID, Actor]:
    """actor_on_whole for many events (a list page), by the events' own ids."""

    brackets = [target.bracket for target in targets if target.bracket is not None]
    on_brackets = await actors_for(user_id, brackets, db) if brackets else {}
    actors = {bracket.event_id: on_brackets[bracket.id] for bracket in brackets}
    if len(actors) < len(targets):
        staff_roles, money_access = await _staff(user_id, db)
        for target in targets:
            if target.bracket is None:
                roles = staff_roles | _owner_roles(user_id, target.event)
                actors[target.event.id] = Actor(
                    user_id, roles, money_access, on_listed_lan_bracket=False
                )
    return actors


def reviewing_claim_of(actor: Actor, claimant_id: uuid.UUID) -> Actor:
    """
    The actor on a listing, as it reviews one of the Event Claims on it. Require a claim action on
    this one, or staff could review their own claim.
    """

    if actor.account_id is None or uuid.UUID(actor.account_id) != claimant_id:
        return actor
    return replace(actor, roles=actor.roles | {"claimant"})


async def require_on_whole(
    actor: Actor,
    target: EventAndBracket,
    action: lifecycle.WholeEventAction,
    db: AsyncSession,
    *,
    lock: bool,
) -> ActingOnWhole:
    """whole_event_for_action, for an event and actor already loaded: who, then when."""

    require(actor, action)
    no_op = await lifecycle.require_on_whole(action, target, db, lock=lock)
    return ActingOnWhole(target, actor, action, no_op)


async def event_for_entrant_action(
    user_id: str | None,
    public_id: str,
    action: Action | Callable[[BracketEvents], Action],
    db: AsyncSession,
    *,
    lock: bool = False,
) -> ActingOn:
    """
    event_for_action for an entrant action, whose who needs the entry or team acting
    (require_entrant, require_team_entrant), so the caller checks it after: when, then who. Its
    stage refusals have always come first.

    ::param action the action, or how to pick it from the event (pulling_out)
    """

    event = await event_by_public_id(public_id, db, lock=lock)
    when = action(event) if callable(action) else action
    return await _acting_on(event, await actor_for(user_id, event, db), when, db, lock=lock)


async def _acting_on(
    event: BracketEvents, actor: Actor, when: Action, db: AsyncSession, *, lock: bool
) -> ActingOn:
    allowed = await lifecycle.require(when, event, db, lock=lock)
    return ActingOn(event, actor, when, allowed.bracket, allowed.stage, allowed.no_op)


async def require_on(
    user_id: str | None, event: BracketEvents, action: Action, db: AsyncSession
) -> Actor:
    """The signed in account acting on the event, once it may do the action."""

    actor = await actor_for(user_id, event, db)
    require(actor, action)
    return actor


async def require_posting_as(
    user_id: str,
    profile_public_id: str,
    action: Literal["post_listed_event", "post_hosted_event"],
    occasion: HostingOccasion,
    db: AsyncSession,
) -> Profiles:
    """
    The host profile the signed in account posts an event as, once it may. This comes before
    there's an event, so the profile is the only thing the account can hold a role on.
    """

    profile = await db.scalar(select(Profiles).where(Profiles.public_id == profile_public_id))
    if profile is None:
        _raise(RULES[action].refusal, host_profile_only=occasion.host_profile_only)
    roles: set[Role] = set()
    if is_own_host_profile(user_id, profile):
        roles.add("hosting_profile_owner")
    if not profile.bracket_hosting:
        roles.add("without_bracket_hosting")
    actor = Actor(user_id, frozenset(roles), money_access=False, on_listed_lan_bracket=False)
    refusal = _refusal(actor, action)
    if refusal is not None:
        _raise(refusal, host_profile_only=occasion.host_profile_only)
    return profile


async def require_staff_action(
    user_id: str,
    action: Literal[
        "post_unowned_event",
        "manage_league_parent",
        "search_addresses_as_staff",
        "find_listed_events",
        "see_event_claims",
    ],
    db: AsyncSession,
) -> None:
    """For an action on no event in particular, so being uSync staff is the only role that counts."""

    staff_roles, money_access = await _staff(user_id, db)
    require(Actor(user_id, staff_roles, money_access, on_listed_lan_bracket=False), action)


async def require_giving_division(
    user_id: str, parents_owner_id: uuid.UUID, db: AsyncSession
) -> None:
    """Refuses making a league that nobody owns its League Parent's owner's, unless the account may."""

    roles, money_access = await _staff(user_id, db)
    if uuid.UUID(user_id) == parents_owner_id:
        roles |= {"league_parent_owner"}
    actor = Actor(user_id, roles, money_access, on_listed_lan_bracket=False)
    require(actor, "give_division_to_parents_owner")


def is_own_host_profile(user_id: str, profile: Profiles) -> bool:
    """Whether the profile is one the account can post events as, bracket hosting aside."""

    return str(profile.account_id) == user_id and profile.type in HOSTING_PROFILE_TYPES


def require_on_new_event(owner_id: uuid.UUID, account_id: uuid.UUID, action: Action) -> None:
    """
    require_for_accounts for an event that isn't stored yet, so nobody but its owner has a role
    on it.
    """

    roles: frozenset[Role] = frozenset({"event_owner"} if account_id == owner_id else ())
    require(Actor(str(account_id), roles, money_access=False, on_listed_lan_bracket=False), action)


def _profiles_of(account_id: str) -> Select[tuple[uuid.UUID]]:
    return select(Profiles.id).where(Profiles.account_id == uuid.UUID(account_id))


def owns_event(user_id: str | None, event: Events) -> bool:
    """
    Whether the account owns the event. Every owner check goes through this, owned_event_clause or
    owned_by_clause, so ownership can't drift between a check and a query.
    """

    return user_id is not None and event.user_id == uuid.UUID(user_id)


def owned_event_clause(user_id: str) -> ColumnElement[bool]:
    """owns_event as a SQL condition on Events, for queries."""

    return Events.user_id == uuid.UUID(user_id)


def owned_by_clause(user_id: str) -> ColumnElement[bool]:
    """owned_event_clause, for queries on bracket_events."""

    return BracketEvents.event.has(owned_event_clause(user_id))


def managed_by_clause(user_id: str) -> ColumnElement[bool]:
    """
    The events the account runs as their owner or an accepted event admin, as a SQL condition on
    bracket_events: its hosting list. Staff aren't counted, as they can run every event.
    """

    accepted = (
        select(BracketEventAdmins.event_id)
        .where(BracketEventAdmins.profile_id.in_(_profiles_of(user_id)))
        .where(BracketEventAdmins.status == "accepted")
    )
    return owned_by_clause(user_id) | BracketEvents.id.in_(accepted)


# ---- running the event: admin invites, who hears about it, who can't play ---------------


async def require_on_invite(
    user_id: str, invite_id: uuid.UUID, action: Action, db: AsyncSession, *, lock: bool
) -> tuple[BracketEventAdmins, BracketEvents]:
    """
    The pending admin invite and its event (row-locked when lock = True), once the signed in
    account may answer it, or the action's refusal. An answered invite is refused like an unknown
    one, so its id tells a stranger nothing.
    """

    pending = (
        select(BracketEventAdmins)
        .where(BracketEventAdmins.id == invite_id)
        .where(BracketEventAdmins.status == "pending")
    )
    invite = await db.scalar(pending)
    if invite is None:
        _refuse_unrelated(None, action)
    query = select(BracketEvents).where(BracketEvents.id == invite.event_id)
    if lock:
        events = await lock_events(query, db)
        # It can have been cancelled, or the whole event deleted, while this waited for the lock.
        if not events or await db.scalar(pending) is None:
            _refuse_unrelated(None, action)
        [event] = events
    else:
        event = (await db.execute(query)).scalar_one()
    invitee = await _as_invitee(await actor_for(user_id, event, db), invite, db)
    held = (await _accounts_roles(event, action, db)).get(user_id, set())
    require(replace(invitee, roles=invitee.roles | held), action)
    await lifecycle.require(action, event, db, lock=lock)
    return invite, event


async def require_removing_admin(
    user_id: str, event: BracketEvents, admin_id: uuid.UUID, db: AsyncSession
) -> tuple[BracketEventAdmins, Actor, Action]:
    """
    The event's admin invite or role, the signed in account, and what it does to it: steps down
    from its own, or removes someone else's. The action's refusal unless it may.
    """

    actor = await actor_for(user_id, event, db)
    admin = await db.scalar(
        select(BracketEventAdmins)
        .where(BracketEventAdmins.id == admin_id)
        .where(BracketEventAdmins.event_id == event.id)
    )
    if admin is None:
        _refuse_unrelated(actor, "remove_event_admin")
    invitee = await _as_invitee(actor, admin, db)
    if can(invitee, "step_down_as_event_admin"):
        return admin, invitee, "step_down_as_event_admin"
    require(actor, "remove_event_admin")
    return admin, actor, "remove_event_admin"


async def _as_invitee(actor: Actor, invite: BracketEventAdmins, db: AsyncSession) -> Actor:
    """The actor, holding the invitee role if the invite is for one of its profiles."""

    if invite.profile_id not in await account_profile_ids(actor.account_id, db):
        return actor
    return replace(actor, roles=actor.roles | {"invitee"})


async def _running_roles(event: BracketEvents, db: AsyncSession) -> dict[str, set[Role]]:
    """{ account id: its roles running the event } for its owner and every invited admin."""

    roles: dict[str, set[Role]] = {}
    if event.event.user_id is not None:
        roles[str(event.event.user_id)] = {"event_owner"}
    for account_id, status in (
        await db.execute(
            select(Profiles.account_id, BracketEventAdmins.status)
            .join(BracketEventAdmins, BracketEventAdmins.profile_id == Profiles.id)
            .where(BracketEventAdmins.event_id == event.id)
        )
    ).tuples():
        roles.setdefault(str(account_id), set()).add(_ADMIN_ROLES[status])
    return roles


async def manager_accounts(event: BracketEvents, db: AsyncSession) -> list[str]:
    """
    The owner and every accepted admin's account: who hears about the event's queue. Staff
    aren't told, as they can run every event.
    """

    return [
        account_id
        for account_id, roles in (await _running_roles(event, db)).items()
        if roles & MANAGERS
    ]


async def everyone_in(target: EventAndBracket, db: AsyncSession) -> set[str]:
    """
    The accounts entered in and running the whole event, its owner included: who hears that it's
    cancelled or deleted.
    """

    owner = {str(target.event.user_id)} if target.event.user_id else set()
    if target.bracket is None:
        return owner
    entries = await entry_accounts(await entries_of(target.bracket.id, db), db)
    return owner.union(await manager_accounts(target.bracket, db), *entries.values())


async def _accounts_roles(
    event: BracketEvents, action: Action, db: AsyncSession
) -> dict[str, set[Role]]:
    """
    { account id: its roles on the event } for everyone running it, and for everyone signed up
    if the action's rule asks (it takes more queries).
    """

    roles = await _running_roles(event, db)
    rule = RULES[action]
    if "signed_up" not in rule.who | rule.barred:
        return roles
    playing = await player_accounts(await entries_of(event.id, db), db)
    registrants = (
        await db.execute(
            select(Profiles.account_id)
            .join(BracketEntries, BracketEntries.profile_id == Profiles.id)
            .where(BracketEntries.event_id == event.id)
        )
    ).scalars()
    for account_id in {*(str(account) for account in registrants)}.union(*playing.values()):
        roles.setdefault(account_id, set()).add("signed_up")
    return roles


async def require_for_accounts(
    event: BracketEvents,
    named_accounts: Sequence[tuple[str, Collection[str]]],
    action: Action,
    db: AsyncSession,
) -> None:
    """
    The action's refusal, naming the first that may not do it, for actions on accounts other than
    the signed in one's: those picked to play, or invited as an admin.

    ::param named_accounts (name, accounts) for each: a profile, or an entrant and its players
    """

    roles = await _accounts_roles(event, action, db)
    for name, accounts in named_accounts:
        for account_id in accounts:
            account = Actor(
                account_id,
                frozenset(roles.get(account_id, set())),
                money_access=False,
                on_listed_lan_bracket=is_listed_lan_bracket(event),
            )
            refusal = _refusal(account, action)
            if refusal is not None:
                _raise(refusal, name)


# ---- entrants -------------------------------------------------------------------------------


TEAM_ROLES: dict[str, EntrantRole] = {
    "owner": "team_owner",
    "captain": "team_captain",
    "player": "team_member",
}


def entry_team_role(team_role: str) -> EntrantRole | None:
    """
    The role a team role (see my_team_roles) gives on the team's entries. Being on the team gives
    a player no part in them until they're picked: until then they see and are refused what anyone
    outside the event is.
    """

    return None if team_role == "player" else TEAM_ROLES[team_role]


async def entered_by_clause(user_id: str, db: AsyncSession) -> ColumnElement[bool]:
    """
    The entries that enter the account in their event, as a SQL condition on bracket_entries: it
    plays for them, or owns or captains their team. It backs both the account's entered list and
    barring staff from events they're entered in, so the two can't disagree.
    """

    mine = _profiles_of(user_id)
    team_ids = [
        team_id
        for team_id, role in (await my_team_roles(user_id, db)).items()
        if entry_team_role(role) is not None
    ]
    return or_(
        BracketEntries.id.in_(
            select(BracketEntryPlayers.entry_id).where(BracketEntryPlayers.profile_id.in_(mine))
        ),
        # With no team to lead (deleted since), whoever entered it.
        BracketEntries.profile_id.in_(mine) & BracketEntries.team_id.is_(None),
        BracketEntries.team_id.in_(team_ids),
    )


def pulling_out(event: BracketEvents) -> Action:
    return "pull_out_of_solo_event" if facts_of(event).team_size == 1 else "pull_out"


async def require_team_entrant(
    actor: Actor, team: Teams | None, action: Action, db: AsyncSession
) -> tuple[Teams, uuid.UUID]:
    """
    The team (None: no such team) the signed in account enters, and the profile it enters it as,
    or the action's refusal.
    """

    if team is None or actor.account_id is None:
        _refuse_unrelated(actor, action)
    role = (await my_team_roles(actor.account_id, db)).get(team.id)
    if role is None:
        _refuse_unrelated(actor, action)
    require(replace(actor, roles=actor.roles | {TEAM_ROLES[role]}), action)
    if role == "owner":
        return team, team.owner_profile_id
    registrant: uuid.UUID = (
        await db.execute(
            select(Profiles.id)
            .join(TeamMembers, TeamMembers.profile_id == Profiles.id)
            .where(TeamMembers.team_id == team.id)
            .where(Profiles.account_id == actor.account_id)
            .order_by(Profiles.created_at, Profiles.id)
            .limit(1)
        )
    ).scalar_one()
    return team, registrant


@dataclass(frozen=True)
class ActorEntrants:
    """
    The entries an actor has a role on, each with the actor holding its roles there, in the
    entries' order.
    """

    held: tuple[tuple[BracketEntries, Actor], ...]

    def acting_for(self, action: Action) -> tuple[BracketEntries, Actor] | None:
        """
        The entry the actor does the action for: of several (a captain's entries in a solo
        event, a match's two sides) the one it plays for, else one it may do the action for,
        the first winning a tie.
        """

        best: tuple[tuple[bool, bool], BracketEntries, Actor] | None = None
        for entry, entrant in self.held:
            rank = ("picked_player" in entrant.roles, can(entrant, action))
            if best is None or rank > best[0]:
                best = (rank, entry, entrant)
        return None if best is None else (best[1], best[2])

    def viewer(self, action: Action) -> tuple[BracketEntries, bool] | None:
        """The actor's own entry and whether it may do the action for it, or None."""

        found = self.acting_for(action)
        return None if found is None else (found[0], can(found[1], action))

    def may_act_for(self, action: Action) -> list[BracketEntries]:
        return [entry for entry, entrant in self.held if can(entrant, action)]


async def actor_entrants(
    actor: Actor, entries: Sequence[BracketEntries], db: AsyncSession
) -> ActorEntrants:
    if actor.account_id is None or not entries:
        return ActorEntrants(())
    mine = await account_profile_ids(actor.account_id, db)
    team_roles = await my_team_roles(actor.account_id, db)
    playing = (
        set(
            (
                await db.execute(
                    select(BracketEntryPlayers.entry_id)
                    .where(BracketEntryPlayers.entry_id.in_([entry.id for entry in entries]))
                    .where(BracketEntryPlayers.profile_id.in_(mine))
                )
            )
            .scalars()
            .all()
        )
        if mine
        else set()
    )
    held: list[tuple[BracketEntries, Actor]] = []
    for entry in entries:
        roles: set[Role] = set()
        if entry.id in playing:
            roles.add("picked_player")
        team_role = team_roles.get(entry.team_id) if entry.team_id else None
        entry_role = entry_team_role(team_role) if team_role else None
        if entry_role is not None:
            roles.add(entry_role)
        if roles:
            held.append((entry, replace(actor, roles=actor.roles | roles)))
    return ActorEntrants(tuple(held))


async def require_entrant(
    actor: Actor, entries: Sequence[BracketEntries], action: Action, db: AsyncSession
) -> tuple[BracketEntries, Actor]:
    """
    The entry of `entries` the actor does the action for (see ActorEntrants.acting_for), with the
    actor holding its roles there, or the action's refusal.
    """

    found = (await actor_entrants(actor, entries, db)).acting_for(action)
    if found is None:
        _refuse_unrelated(actor, action)
    require(found[1], action)
    return found


async def require_chat_member(
    actor: Actor, chat_id: uuid.UUID, action: Action, db: AsyncSession
) -> ChatMembers:
    """
    The actor's membership of the event's match chat it does the action as, or the action's
    refusal.
    """

    if actor.account_id is None:
        _refuse_unrelated(actor, action)
    members = await chat_memberships(actor.account_id, chat_id, db)
    if not members:
        _refuse_unrelated(actor, action)
    member = await acting_membership(actor.account_id, members, db)
    role: EntrantRole = "chat_player" if member.role == "player" else "chat_admin"
    require(replace(actor, roles=actor.roles | {role}), action)
    return member


async def chat_memberships(
    user_id: str, chat_id: uuid.UUID, db: AsyncSession
) -> Sequence[ChatMembers]:
    """The signed in account's memberships of the chat: one per profile of it in the chat."""

    return (
        (
            await db.execute(
                select(ChatMembers)
                .where(ChatMembers.chat_id == chat_id)
                .where(ChatMembers.account_id == user_id)
            )
        )
        .scalars()
        .all()
    )


# ---- acting profile -------------------------------------------------------------------------
# Worked out here from the actor, never sent by the request, so an account can't sign a ruling or
# report as a profile it doesn't act as.
# Staff log by account and email instead: they act for uSync, not as any profile on the event.


async def acting_profile(
    actor: Actor,
    event: BracketEvents,
    db: AsyncSession,
    *,
    sides: Sequence[uuid.UUID] = (),
) -> uuid.UUID | None:
    """
    The profile the actor acts as on the event, first of:

    1. on `sides` (entries: a match's, or the one acted for): the actor's picked player profile
    2. the event owner's host profile, or their oldest profile if the shown host isn't theirs
    3. an event admin's admin profile
    4. None: uSync staff with no profile on the event, or no one

    ::param sides the entries the actor acts in (a match's sides) or for (the reporting entry)
    """

    if actor.account_id is None:
        return None
    mine = _profiles_of(actor.account_id)
    if sides:
        picked = await db.scalar(
            select(BracketEntryPlayers.profile_id)
            .where(BracketEntryPlayers.entry_id.in_(sides))
            .where(BracketEntryPlayers.profile_id.in_(mine))
            .limit(1)
        )
        if picked is not None:
            return picked
    if "event_owner" in actor.roles:
        host: uuid.UUID | None = event.event.host_profile_id
        if host is not None and await db.scalar(select(mine.where(Profiles.id == host).exists())):
            return host
        return await _oldest_profile(actor.account_id, db)
    if "event_admin" in actor.roles:
        admin: uuid.UUID = (
            await db.execute(
                select(BracketEventAdmins.profile_id)
                .where(BracketEventAdmins.event_id == event.id)
                .where(BracketEventAdmins.profile_id.in_(mine))
                .where(BracketEventAdmins.status == "accepted")
                .order_by(BracketEventAdmins.created_at)
                .limit(1)
            )
        ).scalar_one()
        return admin
    return None


async def chatting_profile(
    actor: Actor, event: BracketEvents, db: AsyncSession
) -> uuid.UUID | None:
    """
    The profile an actor who may join the event's match chats joins them as: its acting profile, or
    uSync staff's oldest one, as every chat member is a profile. None if the account has none.
    """

    acting = await acting_profile(actor, event, db)
    if acting is not None or actor.account_id is None:
        return acting
    return await _oldest_profile(actor.account_id, db)


async def profiles_chatting_as_staff(chat_id: uuid.UUID, db: AsyncSession) -> frozenset[uuid.UUID]:
    """
    The profiles in a match chat whose account is there only as uSync staff. The chat never says who
    they are, so people contact uSync and not that person.
    """

    joined = (
        (
            await db.execute(
                select(ChatMembers, BracketEvents)
                .join(MatchChats, MatchChats.chat_id == ChatMembers.chat_id)
                .join(BracketEvents, BracketEvents.id == MatchChats.event_id)
                .where(ChatMembers.chat_id == chat_id, ChatMembers.role == "admin")
            )
        )
        .tuples()
        .all()
    )
    as_staff: set[uuid.UUID] = set()
    for member, event in joined:
        actor = await actor_for(str(member.account_id), event, db)
        # An event admin removed since isn't staff, and may do nothing here any more.
        if _allowed_as(actor, "join_match_chat") and only_as_staff(actor, "join_match_chat"):
            as_staff.add(member.profile_id)
    return frozenset(as_staff)


async def _oldest_profile(account_id: str, db: AsyncSession) -> uuid.UUID | None:
    oldest: uuid.UUID | None = await db.scalar(
        _profiles_of(account_id).order_by(Profiles.created_at, Profiles.id).limit(1)
    )
    return oldest


async def acting_membership(
    user_id: str, members: Sequence[ChatMembers], db: AsyncSession
) -> ChatMembers:
    """
    Of the account's memberships of one match chat (at least one), the one for its acting
    profile there: its picked player profile on the match, else the one it runs the event as. A
    membership left by a profile it no longer acts as (the owner's host profile changed) still
    counts, the player one first, so the account keeps its place in the chat.
    """

    if len(members) == 1:
        return members[0]
    event, match = (
        await db.execute(
            select(BracketEvents, BracketMatches)
            .join(MatchChats, MatchChats.event_id == BracketEvents.id)
            .join(BracketMatches, BracketMatches.id == MatchChats.match_id)
            .where(MatchChats.chat_id == members[0].chat_id)
        )
    ).one()
    sides = [side for side in (match.entry_a_id, match.entry_b_id) if side]
    profile_id = await acting_profile(await actor_for(user_id, event, db), event, db, sides=sides)
    acting = next((member for member in members if member.profile_id == profile_id), None)
    if acting is not None:
        return acting
    return min(members, key=lambda member: member.role != "player")
