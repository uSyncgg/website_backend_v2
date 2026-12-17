import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict, DomainError, NotAllowed, NotFound
from app.models.admin import Admins
from app.models.brackets import BracketEntryPlayers, BracketEventAdmins, BracketEvents
from app.models.host_data import Events
from app.models.users import Profiles, ProfileType
from app.services.bracket_access import is_listed_lan_bracket

# Who may do what to an event, listed or hosted (ADR backend-0007). A service works out the actor
# (actor_for: the signed in account and its roles on the event), then calls require(actor, action)
# for one of the named actions below. RULES holds every action's rule: who may, and the refusal
# everyone else gets, with the status code each action has always had.
#
# Roles on an event:
# - event_owner: the account in events.user_id. The profile shown as the host gives nobody access.
# - event_admin: an account with an accepted admin invite for the event, on any of its profiles.
# - usync_staff: in the admins table. Money access (admins.can_manage_money) is a capability of
#   staff, not a role of its own: rules name it as "money_staff".
#
# To add an action: add its name to Action and its Rule to RULES (a test fails until both are
# there), then call require(actor, "<name>") in the service, after its state checks. New roles
# (team roles, picked player) go in Role and are worked out in actor_for; new facts about the
# actor (the profile it acts as) are new Actor fields.
#
# require_admin (app/core/dependencies.py) stays a coarse gate on the admin routes: "is this request
# from uSync staff?" plus the audit log. It never gains per-event logic; that belongs here.

Role = Literal["event_owner", "event_admin", "usync_staff"]

# Who a rule lets act: a role, or uSync staff with money access.
Who = Literal[Role, "money_staff"]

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
    """

    who: frozenset[Who]
    refusal: Refusal
    also_on_listed: frozenset[Who] = frozenset()
    listed_refusal: Refusal | None = None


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
        return who in self.roles


EVENT_NOT_FOUND = Refusal(NotFound, "Event not found.")

# The owner and accepted event admins run the event; on a listed LAN's bracket uSync staff do too.
MANAGERS: frozenset[Who] = frozenset({"event_owner", "event_admin"})
STAFF: frozenset[Who] = frozenset({"usync_staff"})
OWNER: frozenset[Who] = frozenset({"event_owner"})
MONEY_STAFF: frozenset[Who] = frozenset({"money_staff"})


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
