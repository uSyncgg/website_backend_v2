import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, NamedTuple, NoReturn

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict, DomainError, NotAllowed, NotFound
from app.models.admin import Admins
from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEventAdmins,
    BracketEvents,
    BracketMatches,
)
from app.models.chat import ChatMembers, MatchChats
from app.models.host_data import Events
from app.models.teams import Teams
from app.models.users import Profiles, ProfileType
from app.services.bracket_access import is_listed_lan_bracket
from app.services.entries import my_team_roles
from app.services.naming import account_profile_ids

# Who may do what to an event, listed or hosted (ADR backend-0007). A service works out the actor
# (actor_for: the signed in account and its roles on the event), then calls require(actor, action)
# for one of the named actions below. RULES holds every action's rule: who may, and the refusal
# everyone else gets, with the status code each action has always had.
#
# Roles on an event:
# - event_owner: the account in events.user_id. It can't play in the event, and its wallet funds
#   the guarantee and gets the host's share (event_money.owner_account). The profile shown as the
#   host gives nobody anything: an owned event shows one of its owner's profiles (event creation
#   only takes one of the poster's), an unowned one can show anyone's.
# - event_admin: an account with an accepted admin invite for the event, on any of its profiles.
# - usync_staff: in the admins table. Money access (admins.can_manage_money) is a capability of
#   staff, not a role of its own: rules name it as "money_staff".
#
# Entrant actions are for a team, an entry or a match chat, so their roles (EntrantRole) are worked
# out on it: require_team_entrant, require_entrant and require_chat_member find it, add the
# account's roles on it to the actor and require the action.
#
# To add an action: add its name to Action and its Rule to RULES (a test fails until both are
# there), then call require(actor, "<name>") in the service, after its state checks. New roles
# go in Role and are worked out in actor_for; new facts about the actor (the profile it acts as)
# are new Actor fields.
#
# require_admin (app/core/dependencies.py) stays a coarse gate on the admin routes: "is this request
# from uSync staff?" plus the audit log. It never gains per-event logic; that belongs here.

# Roles on an entrant (require_team_entrant, require_entrant) or a match chat
# (require_chat_member):
# - team_owner, team_captain, team_member: the account's role on the entrant's team.
# - picked_player: one of the account's profiles is on the entry's roster.
# - chat_player, chat_admin: the account's membership of a match chat.
EntrantRole = Literal[
    "team_owner", "team_captain", "team_member", "picked_player", "chat_player", "chat_admin"
]

Role = Literal["event_owner", "event_admin", "usync_staff", EntrantRole]

# Who a rule lets act: a role, uSync staff with money access, or any signed in account.
Who = Literal[Role, "money_staff", "anyone"]

Action = Literal[
    # canManage on the event page and in event lists: may run the event.
    "manage_event",
    "edit_best_of",
    # Every event detail but the best of.
    "edit_details",
    "delay",
    "remove_entrant",
    "save_draft",
    "publish",
    "reset_draft",
    "rule_on_match",
    "see_decisions",
    "revert_ruling",
    "see_issue_queue",
    "claim_issue",
    "dismiss_issue",
    "join_match_chat",
    "delete_event",
    "invite_event_admin",
    # Removing someone else's admin role or invite. Anyone can step down from their own.
    "remove_event_admin",
    "cancel_event",
    # Reporting, no-shows, disputes and match chats: none apply on a listed LAN's bracket.
    "side_action",
    "register",
    "request_auto_pay",
    "set_roster",
    "pull_out",
    "pull_out_of_solo_event",
    "report_result",
    "report_no_show",
    "dispute_after_advancing",
    "call_admin",
    # uSync staff's admin routes (app/routers/admin.py). require_admin lets only staff through, so
    # these rules restate it per event; the money one also needs money access.
    "create_listed_bracket",
    "see_listed_bracket_entrants",
    "add_listed_bracket_entrant",
    "change_listed_bracket_entrant",
    "remove_listed_bracket_entrant",
    # Throw a published bracket away, on any event (hosted too) until a match has a result.
    "reset_published_bracket",
    "preview_playoff",
    "check_playoff",
    "build_playoff",
    "reset_playoff",
    # Cancel and refund any event, finished or not.
    "cancel_any_event",
]


class Refusal(NamedTuple):
    error: type[DomainError]
    message: str


@dataclass(frozen=True)
class Rule:
    """
    Who may do an action, and what everyone else gets.

    ::param who may do it on any event
    ::param refusal raised for everyone else
    ::param also_on_listed may also do it on a listed LAN's bracket
    ::param listed_refusal the action doesn't apply to a listed LAN's bracket: raised there even
        for those `who` allows (others still get `refusal`)
    ::param untied_refusal raised instead of `refusal` for those holding none of `tied`
    ::param tied who gets `refusal` rather than `untied_refusal` (those `who` allows aside)
    """

    who: frozenset[Who]
    refusal: Refusal
    also_on_listed: frozenset[Who] = frozenset()
    listed_refusal: Refusal | None = None
    untied_refusal: Refusal | None = None
    tied: frozenset[Who] = frozenset()


@dataclass(frozen=True)
class Actor:
    """
    The signed in account (None when signed out) acting on one event, and its roles on it.
    """

    account_id: str | None
    roles: frozenset[Role]
    # uSync staff only: may manage money.
    money_access: bool
    # The event is a listed LAN's bracket: some rules allow more, or refuse, there.
    on_listed_lan_bracket: bool

    def holds(self, who: Who) -> bool:
        if who == "money_staff":
            return "usync_staff" in self.roles and self.money_access
        if who == "anyone":
            return True
        return who in self.roles


EVENT_NOT_FOUND = Refusal(NotFound, "Event not found.")

# The owner and accepted event admins run the event; on a listed LAN's bracket uSync staff do too.
MANAGERS: frozenset[Who] = frozenset({"event_owner", "event_admin"})
STAFF: frozenset[Who] = frozenset({"usync_staff"})
OWNER: frozenset[Who] = frozenset({"event_owner"})
MONEY_STAFF: frozenset[Who] = frozenset({"money_staff"})


TEAM_OWNER_OR_CAPTAIN: frozenset[Who] = frozenset({"team_owner", "team_captain"})
NOT_IN_MATCH = Refusal(
    NotAllowed, "Only a player in this match (or the team's owner or captain) can do that."
)


def _entering() -> Rule:
    """
    The team owner or a captain may. A team member gets 403; anyone else 404, hiding the team.
    """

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
        untied_refusal=Refusal(NotFound, "You're not signed up."),
        tied=frozenset({"team_member", "picked_player"}),
    )


SIDE_ACTIONS = Refusal(
    NotAllowed,
    "uSync staff enter this bracket's results, so teams can't report, dispute or chat here.",
)

# What entrants do. Today a side's team owner and captains report for it as well as its picked
# players (#236 limits that to picked players).
MATCH_SIDE: frozenset[Who] = TEAM_OWNER_OR_CAPTAIN | {"picked_player"}
ENTRANT_RULES: dict[Action, Rule] = {
    "side_action": Rule(frozenset({"anyone"}), SIDE_ACTIONS, listed_refusal=SIDE_ACTIONS),
    "register": _entering(),
    "request_auto_pay": _entering(),
    "set_roster": Rule(
        TEAM_OWNER_OR_CAPTAIN,
        Refusal(NotAllowed, "Only the team's owner or a captain can pick its players."),
        untied_refusal=NOT_IN_MATCH,
        tied=frozenset({"picked_player"}),
    ),
    "pull_out": _pulling_out(TEAM_OWNER_OR_CAPTAIN),
    # In a solo event the entrant is the player, who may pull it out too.
    "pull_out_of_solo_event": _pulling_out(MATCH_SIDE),
    "report_result": Rule(MATCH_SIDE, NOT_IN_MATCH),
    "report_no_show": Rule(MATCH_SIDE, NOT_IN_MATCH),
    "dispute_after_advancing": Rule(MATCH_SIDE, NOT_IN_MATCH),
    # A match chat's players; a manager who joined it is a member, but as its admin.
    "call_admin": Rule(
        frozenset({"chat_player"}),
        Refusal(NotAllowed, "Only the players in this match can call an admin."),
        untied_refusal=Refusal(NotAllowed, "You're not in this chat."),
        tied=frozenset({"chat_admin"}),
    ),
}

# What require_admin (app/core/dependencies.py) answers everyone but staff.
STAFF_ONLY = Refusal(NotAllowed, "Admins only")


def _managing(listed_refusal: Refusal | None = None) -> Rule:
    """Managers may; everyone else gets 404, so it doesn't show the event exists."""

    return Rule(MANAGERS, EVENT_NOT_FOUND, STAFF, listed_refusal)


RULES: dict[Action, Rule] = {
    "manage_event": _managing(),
    "edit_best_of": _managing(),
    "edit_details": _managing(
        Refusal(
            Conflict,
            "A listed LAN's bracket only lets uSync staff change its best of. Its sign-ups and "
            "money are the listed LAN's passes.",
        )
    ),
    "delay": _managing(),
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
    # Staff can't: a listed LAN's bracket has no match chats, and staff don't run hosted events.
    "join_match_chat": Rule(MANAGERS, EVENT_NOT_FOUND),
    # The owner; for a listed LAN's bracket also staff with money access (logged as staff).
    "delete_event": Rule(OWNER, EVENT_NOT_FOUND, MONEY_STAFF),
    "invite_event_admin": Rule(OWNER, EVENT_NOT_FOUND, MONEY_STAFF),
    "remove_event_admin": Rule(OWNER, Refusal(NotFound, "Admin not found."), MONEY_STAFF),
    # Only the owner. Staff cancel any event through their own route.
    "cancel_event": Rule(OWNER, EVENT_NOT_FOUND),
    **ENTRANT_RULES,
    # Staff only, on any event. The listed LAN bracket ones 404 a hosted event before this check.
    "create_listed_bracket": Rule(STAFF, STAFF_ONLY),
    "see_listed_bracket_entrants": Rule(STAFF, STAFF_ONLY),
    "add_listed_bracket_entrant": Rule(STAFF, STAFF_ONLY),
    "change_listed_bracket_entrant": Rule(STAFF, STAFF_ONLY),
    "remove_listed_bracket_entrant": Rule(STAFF, STAFF_ONLY),
    "reset_published_bracket": Rule(STAFF, STAFF_ONLY),
    "preview_playoff": Rule(STAFF, STAFF_ONLY),
    "check_playoff": Rule(STAFF, STAFF_ONLY),
    "build_playoff": Rule(STAFF, STAFF_ONLY),
    "reset_playoff": Rule(STAFF, STAFF_ONLY),
    "cancel_any_event": Rule(
        MONEY_STAFF, Refusal(NotAllowed, "Only admins allowed to manage money can do this.")
    ),
}


def _refusal(actor: Actor, action: Action) -> Refusal | None:
    """The refusal the actor gets for the action, or None if it may do it."""

    rule = RULES[action]
    who = rule.who | rule.also_on_listed if actor.on_listed_lan_bracket else rule.who
    if not any(actor.holds(w) for w in who):
        if rule.untied_refusal is not None and not any(actor.holds(w) for w in rule.tied):
            return rule.untied_refusal
        return rule.refusal
    return rule.listed_refusal if actor.on_listed_lan_bracket else None


def can(actor: Actor, action: Action) -> bool:
    """Whether the actor may do the action: require, without raising."""

    return _refusal(actor, action) is None


def require(actor: Actor, action: Action) -> None:
    """Raises the action's refusal (a DomainError) unless the actor may do it."""

    refusal = _refusal(actor, action)
    if refusal is not None:
        raise refusal.error(refusal.message)


async def actor_for(user_id: str | None, event: BracketEvents, db: AsyncSession) -> Actor:
    """The signed in account acting on the event."""

    return (await actors_for(user_id, [event], db))[event.id]


async def actors_for(
    user_id: str | None, events: Sequence[BracketEvents], db: AsyncSession
) -> dict[uuid.UUID, Actor]:
    """actor_for for many events (a list page), with one lookup each for staff and event admins."""

    staff = None
    admin_of: set[uuid.UUID] = set()
    if user_id is not None:
        staff = (
            await db.execute(
                select(Admins.can_manage_money).where(Admins.user_id == uuid.UUID(user_id))
            )
        ).first()
        admin_of = await admin_event_ids(user_id, db, [e.id for e in events])
    out: dict[uuid.UUID, Actor] = {}
    for event in events:
        roles: set[Role] = set()
        if owns_event(user_id, event):
            roles.add("event_owner")
        if event.id in admin_of:
            roles.add("event_admin")
        if staff is not None:
            roles.add("usync_staff")
        out[event.id] = Actor(
            account_id=user_id,
            roles=frozenset(roles),
            money_access=staff is not None and staff[0] is True,
            on_listed_lan_bracket=is_listed_lan_bracket(event),
        )
    return out


async def staff_actor(user_id: str, db: AsyncSession) -> Actor:
    """
    The signed in account acting as uSync staff before there's an event to act on: creating a
    listed LAN's bracket. It has no other role on an event that doesn't exist yet.
    """

    staff = (
        await db.execute(
            select(Admins.can_manage_money).where(Admins.user_id == uuid.UUID(user_id))
        )
    ).first()
    return Actor(
        account_id=user_id,
        roles=frozenset({"usync_staff"}) if staff is not None else frozenset(),
        money_access=staff is not None and staff[0] is True,
        on_listed_lan_bracket=True,
    )


def owns_event(user_id: str | None, event: BracketEvents) -> bool:
    """
    Whether the account owns the event. Every owner check goes through this or owned_by_clause.
    The API sends it as `isEventOwner`.
    """

    return user_id is not None and event.event.user_id == uuid.UUID(user_id)


def owned_by_clause(user_id: str) -> ColumnElement[bool]:
    """owns_event as a SQL condition on bracket_events, for queries."""

    return BracketEvents.event.has(Events.user_id == uuid.UUID(user_id))


async def admin_event_ids(
    user_id: str | None, db: AsyncSession, among: Sequence[uuid.UUID] | None = None
) -> set[uuid.UUID]:
    """
    Events one of the account's profiles has accepted an admin invite for, of `among` if given.
    """

    if not user_id:
        return set()
    mine = select(Profiles.id).where(Profiles.account_id == user_id)
    query = (
        select(BracketEventAdmins.event_id)
        .where(BracketEventAdmins.profile_id.in_(mine))
        .where(BracketEventAdmins.status == "accepted")
    )
    if among is not None:
        query = query.where(BracketEventAdmins.event_id.in_(among))
    return set((await db.execute(query)).scalars().all())


TEAM_ROLES: dict[str, EntrantRole] = {
    "owner": "team_owner",
    "captain": "team_captain",
    "player": "team_member",
}


def _refuse_unrelated(actor: Actor, action: Action) -> NoReturn:
    """Refuses an actor with no role on what the action is for (no such team, entry or chat)."""

    refusal = _refusal(actor, action) or RULES[action].refusal
    raise refusal.error(refusal.message)


async def require_team_entrant(
    user_id: str, event: BracketEvents, team: Teams | None, action: Action, db: AsyncSession
) -> tuple[Teams, Actor]:
    """
    The team (None: no such team) the signed in account enters in the event, and the account
    with its role on the team, or the action's refusal.
    """

    actor = await actor_for(user_id, event, db)
    role = (await my_team_roles(user_id, db)).get(team.id) if team else None
    if team is None or role is None:
        _refuse_unrelated(actor, action)
    entrant = replace(actor, roles=actor.roles | {TEAM_ROLES[role]})
    require(entrant, action)
    return team, entrant


async def require_entrant(
    user_id: str,
    event: BracketEvents,
    entries: Sequence[BracketEntries],
    action: Action,
    db: AsyncSession,
) -> BracketEntries:
    """
    The entry of `entries` the signed in account does the action for, or the action's refusal.
    Of several (a captain's entries in a solo event, a match's two sides) it's the one it plays
    for, else one it may do the action for.
    """

    actor = await actor_for(user_id, event, db)
    found = await _entrant_actor(user_id, actor, entries, action, db)
    if found is None:
        _refuse_unrelated(actor, action)
    entrant, entry = found
    require(entrant, action)
    return entry


async def _entrant_actor(
    user_id: str,
    actor: Actor,
    entries: Sequence[BracketEntries],
    action: Action,
    db: AsyncSession,
) -> tuple[Actor, BracketEntries] | None:
    """The actor with its roles on the entry it acts for, or None if it has none on any."""

    if not entries:
        return None
    mine = await account_profile_ids(user_id, db)
    team_roles = await my_team_roles(user_id, db)
    playing = (
        set(
            (
                await db.execute(
                    select(BracketEntryPlayers.entry_id)
                    .where(BracketEntryPlayers.entry_id.in_([e.id for e in entries]))
                    .where(BracketEntryPlayers.profile_id.in_(mine))
                )
            )
            .scalars()
            .all()
        )
        if mine
        else set()
    )
    best: tuple[tuple[bool, bool], Actor, BracketEntries] | None = None
    # Ranked by (plays for it, may do the action), first wins a tie.
    for entry in entries:
        roles: set[Role] = set()
        # An entry whose team was deleted (only possible once its bracket went live) has no team
        # roles left: the profile that entered it acts for it like its players.
        if entry.id in playing or (entry.team_id is None and entry.profile_id in mine):
            roles.add("picked_player")
        team_role = team_roles.get(entry.team_id) if entry.team_id else None
        if team_role is not None:
            roles.add(TEAM_ROLES[team_role])
        if not roles:
            continue
        candidate = replace(actor, roles=actor.roles | roles)
        rank = ("picked_player" in roles, can(candidate, action))
        if best is None or rank > best[0]:
            best = (rank, candidate, entry)
    return None if best is None else (best[1], best[2])


async def require_chat_member(
    user_id: str, event: BracketEvents, chat_id: uuid.UUID, action: Action, db: AsyncSession
) -> ChatMembers:
    """
    The signed in account's membership of the event's match chat it does the action as (the one
    for its acting profile, if it has several), or the action's refusal.
    """

    actor = await actor_for(user_id, event, db)
    rows = (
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
    if not rows:
        _refuse_unrelated(actor, action)
    member = await acting_membership(actor, event, rows, db)
    role: EntrantRole = "chat_player" if member.role == "player" else "chat_admin"
    require(replace(actor, roles=actor.roles | {role}), action)
    return member


# ---- who runs the event, who can't play, whose entrant shows ---------------------------------


async def manager_accounts(event: BracketEvents, db: AsyncSession) -> list[str]:
    """
    The owner and every accepted admin's account: who hears about the event's queue.
    """

    admins = (
        (
            await db.execute(
                select(Profiles.account_id)
                .join(BracketEventAdmins, BracketEventAdmins.profile_id == Profiles.id)
                .where(BracketEventAdmins.event_id == event.id)
                .where(BracketEventAdmins.status == "accepted")
            )
        )
        .scalars()
        .all()
    )
    return [str(a) for a in (event.event.user_id, *admins) if a]


async def accounts_that_cant_play(event: BracketEvents, db: AsyncSession) -> set[str]:
    """
    The owner and every invited event admin's account (accepted or not), as they help run the
    event. The profile shown as the host has no say: an owned event shows one of its owner's
    profiles, and an unowned one's shown host can play.
    """

    admins = (
        (
            await db.execute(
                select(Profiles.account_id)
                .join(BracketEventAdmins, BracketEventAdmins.profile_id == Profiles.id)
                .where(BracketEventAdmins.event_id == event.id)
            )
        )
        .scalars()
        .all()
    )
    return {str(a) for a in (event.event.user_id, *admins) if a}


async def viewer_entry(
    user_id: str | None,
    entries: list[BracketEntries],
    db: AsyncSession,
    team_roles: dict[uuid.UUID, str] | None = None,
    solo: bool = False,
    players_act: bool = False,
) -> tuple[BracketEntries, bool] | None:
    """
    The signed in account's entrant in an event and whether it can act for it, as (entry, can_act),
    or None. It's theirs if they play for it, or own / captain / play on its team. In a solo event
    a team can have several entries, so the one they play for wins, and the player can act for
    their own entry as well as the team's owner and captains. With players_act (match actions:
    reporting, no-shows, disputes) every picked player can act for their entry too.
    """

    if not user_id or not entries:
        return None
    mine = await account_profile_ids(user_id, db)
    roles = team_roles if team_roles is not None else await my_team_roles(user_id, db)
    playing = (
        set(
            (
                await db.execute(
                    select(BracketEntryPlayers.entry_id)
                    .where(BracketEntryPlayers.entry_id.in_([e.id for e in entries]))
                    .where(BracketEntryPlayers.profile_id.in_(mine))
                )
            )
            .scalars()
            .all()
        )
        if mine
        else set()
    )
    found: tuple[BracketEntries, bool] | None = None

    def rank(entry: BracketEntries, can_act: bool) -> tuple[bool, bool]:
        return (entry.id in playing, can_act)

    for x in entries:
        if x.team_id is None:
            is_mine = can_act = x.profile_id in mine or x.id in playing
        else:
            role = roles.get(x.team_id)
            is_mine = role is not None or x.id in playing
            can_act = role in ("owner", "captain") or ((solo or players_act) and x.id in playing)
        if is_mine and (found is None or rank(x, can_act) > rank(*found)):
            found = (x, can_act)
    return found


# ---- acting profile -------------------------------------------------------------------------
# The profile an account acts as on an event, named wherever it acts: event issue claims and
# dismissals, rulings and their reverts, draft brackets, match reports and match chats. The request
# never sends one; it's worked out here, from the actor. The staff action log names the account
# and its email instead, never a profile.


async def acting_profile(
    actor: Actor,
    event: BracketEvents,
    db: AsyncSession,
    *,
    sides: Sequence[uuid.UUID] = (),
    for_entry: bool = False,
) -> uuid.UUID | None:
    """
    The profile the actor acts as on the event, first of:

    1. on `sides` (entries: a match's, or the one acted for): the actor's picked player profile
    2. for_entry (acting for one of `sides` as its team's owner or captain, not picked): the
       account's player profile, else its org profile, else any of its profiles
    3. the event owner's host profile, or their oldest profile if the shown host isn't theirs
    4. an event admin's admin profile
    5. None: uSync staff with no profile on the event, or no one

    ::param sides the entries the actor acts in (a match's sides) or for (the reporting entry)
    ::param for_entry the caller checked the actor may act for the entry in `sides`
    """

    if actor.account_id is None:
        return None
    mine = select(Profiles.id).where(Profiles.account_id == uuid.UUID(actor.account_id))
    if sides:
        picked = await db.scalar(
            select(BracketEntryPlayers.profile_id)
            .where(BracketEntryPlayers.entry_id.in_(sides))
            .where(BracketEntryPlayers.profile_id.in_(mine))
            .limit(1)
        )
        if picked is not None:
            return picked
    if for_entry:
        by_type: dict[ProfileType, uuid.UUID] = dict(
            (
                await db.execute(
                    select(Profiles.type, Profiles.id).where(
                        Profiles.account_id == uuid.UUID(actor.account_id)
                    )
                )
            )
            .tuples()
            .all()
        )
        return by_type.get("player") or by_type.get("org") or next(iter(by_type.values()), None)
    if "event_owner" in actor.roles:
        host: uuid.UUID | None = event.event.host_profile_id
        if host is not None and await db.scalar(select(mine.where(Profiles.id == host).exists())):
            return host
        oldest: uuid.UUID | None = await db.scalar(
            mine.order_by(Profiles.created_at, Profiles.id).limit(1)
        )
        return oldest
    if "event_admin" in actor.roles:
        admin: uuid.UUID | None = await db.scalar(
            select(BracketEventAdmins.profile_id)
            .where(BracketEventAdmins.event_id == event.id)
            .where(BracketEventAdmins.profile_id.in_(mine))
            .where(BracketEventAdmins.status == "accepted")
        )
        return admin
    return None


async def acting_membership(
    actor: Actor, event: BracketEvents, members: Sequence[ChatMembers], db: AsyncSession
) -> ChatMembers:
    """
    Of the account's memberships of one of the event's match chats (at least one), the one for
    its acting profile there: its picked player profile on the match, else the one it runs the
    event as. A membership left by a profile it no longer acts as (the owner's host profile
    changed) still counts, the player one first.
    """

    if len(members) > 1:
        match = await db.scalar(
            select(BracketMatches)
            .join(MatchChats, MatchChats.match_id == BracketMatches.id)
            .where(MatchChats.chat_id == members[0].chat_id)
        )
        sides = [s for s in (match.entry_a_id, match.entry_b_id) if s] if match else []
        profile_id = await acting_profile(actor, event, db, sides=sides)
        acting = next((m for m in members if m.profile_id == profile_id), None)
        if acting is not None:
            return acting
    return min(members, key=lambda m: m.role != "player")
