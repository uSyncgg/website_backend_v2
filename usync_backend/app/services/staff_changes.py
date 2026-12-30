import uuid
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin import MoneyRecord
from app.models.users import UsersParent
from app.services import bracket_access as access
from app.services import event_permissions as permissions
from app.services.admin_audit import log_staff_action, old_and_new
from app.services.event_actions import Action
from app.services.event_identity import EventAndBracket
from app.services.event_permissions import ActingOn, ActingOnWhole, Actor
from app.services.notifications import notify

# What uSync staff change on someone's event: each change is in the admin audit log under whoever
# made it, and the event's owner is told that uSync staff did, never who, so they contact uSync and
# not that person. Neither happens for what an account may do anyway, by owning or helping run the
# event.
#
# Call these in the change's own transaction, once it's allowed. The caller commits.

# Also what the audit log calls them.
StaffChange = Literal[
    "event_edit",
    "event_delay",
    "event_entrant_remove",
    "event_draft_save",
    "event_draft_reset",
    "event_publish",
    "event_bracket_reset",
    "event_match_ruling",
    "event_ruling_revert",
    "event_issue_claim",
    "event_issue_dismiss",
    "event_chat_join",
]

_TOLD: dict[StaffChange, str] = {
    "event_edit": "uSync staff edited {event}.",
    "event_delay": "uSync staff moved the start of {event}.",
    "event_entrant_remove": "uSync staff removed an entrant from {event}.",
    "event_draft_save": "uSync staff seeded the bracket for {event}.",
    "event_draft_reset": "uSync staff reset the draft bracket for {event}.",
    "event_publish": "uSync staff published the bracket for {event}.",
    "event_bracket_reset": "uSync staff reset the published bracket for {event}.",
    "event_match_ruling": "uSync staff ruled on a match in {event}.",
    "event_ruling_revert": "uSync staff reverted a ruling in {event}.",
    "event_issue_claim": "uSync staff are looking into an issue in {event}.",
    "event_issue_dismiss": "uSync staff dismissed an issue in {event}.",
    "event_chat_join": "uSync staff joined a match chat in {event}.",
}


async def record(
    actor: Actor,
    action: Action,
    target: EventAndBracket,
    change: StaffChange,
    db: AsyncSession,
    details: MoneyRecord | None = None,
) -> None:
    """
    Audit logs the change and tells the event's owner, if the actor could only make it as staff.

    ::param action the named action that allowed it
    ::param details what the log says beyond the event, such as an edit's admin_audit.old_and_new
    """

    if await log(actor, action, target, change, db, details):
        tell_owner(target, change, actor.account_id, db)


async def record_edit(
    acting: ActingOnWhole, before: MoneyRecord, after: MoneyRecord, db: AsyncSession
) -> None:
    """
    record, for an edit of a whole event's details: with what it changed, unless it changed nothing.

    ::param before the same fields as `after`, as they were
    """

    changes = old_and_new(before, after)
    if changes:
        await record(acting.actor, acting.action, acting.target, "event_edit", db, changes)


async def record_on_bracket(
    acting: ActingOn,
    action: Action,
    change: StaffChange,
    db: AsyncSession,
    details: MoneyRecord | None = None,
) -> None:
    """
    record, for a hosted event's bracket and entrants. A listed LAN's bracket is uSync staff's own
    work, so running it isn't recorded. Its start is its LAN's, so moving that is (record).
    """

    if not access.is_listed_lan_bracket(acting.event):
        target = EventAndBracket(acting.event.event, acting.event)
        await record(acting.actor, action, target, change, db, details)


async def log(
    actor: Actor,
    action: Action,
    target: EventAndBracket,
    logged_as: str,
    db: AsyncSession,
    details: MoneyRecord | None = None,
) -> bool:
    """Record without telling the owner. Whether it was logged: the actor did it only as staff."""

    if actor.account_id is None or not permissions.only_as_staff(actor, action):
        return False
    email = (
        await db.execute(
            select(UsersParent.email).where(UsersParent.id == uuid.UUID(actor.account_id))
        )
    ).scalar_one()
    log_staff_action(
        db,
        {"sub": actor.account_id, "email": email},
        logged_as,
        {"event_id": target.public_id, "event_name": target.name, **(details or {})},
    )
    return True


def tell_owner(
    target: EventAndBracket, change: StaffChange, staff_id: str | None, db: AsyncSession
) -> None:
    """
    For a staff change that's audit logged elsewhere. Nobody is told if the event has no owner, or
    its owner is the one who made the change.
    """

    owner = target.event.user_id
    if owner is None or str(owner) == staff_id:
        return
    notify(
        db,
        [owner],
        "staff_changed_event",
        {
            "event_id": target.public_id,
            "event_name": target.name,
            "summary": _TOLD[change].format(event=target.name),
        },
    )
