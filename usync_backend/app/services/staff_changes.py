import uuid
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin import ActionDetails
from app.models.brackets import BracketEvents, NotificationData
from app.models.host_data import Events
from app.models.users import UsersParent
from app.services import event_permissions as permissions
from app.services.admin_audit import log_staff_action, old_and_new
from app.services.event_actions import Action
from app.services.event_identity import EventAndBracket, facts_of
from app.services.event_permissions import ActingOn, ActingOnWhole, Actor
from app.services.notifications import about_bracket, about_event, notify

# What uSync staff change on someone's event: each change is in the admin audit log under whoever
# made it, and the event's owner is told that uSync staff did, never who, so they contact uSync and
# not that person. Neither happens for what an account may do anyway, by owning or helping run the
# event. A listed LAN's bracket is its owner's too, whoever created it.
#
# Call these in the change's own transaction, once it's allowed. The caller commits.

# Also what the audit log calls them, except for a deleted bracket (record_deleted_bracket).
StaffChange = Literal[
    "event_edit",
    "event_delay",
    "event_bracket_create",
    "event_bracket_delete",
    "event_entrant_add",
    "event_entrant_edit",
    "event_entrant_remove",
    "event_draft_save",
    "event_draft_reset",
    "event_publish",
    "event_bracket_reset",
    "event_playoff_build",
    "event_playoff_reset",
    "event_match_ruling",
    "event_ruling_revert",
    "event_issue_claim",
    "event_issue_dismiss",
    "event_chat_join",
]

_TOLD: dict[StaffChange, str] = {
    "event_edit": "uSync staff edited {event}.",
    "event_delay": "uSync staff moved the start of {event}.",
    "event_bracket_create": "uSync staff created the bracket for {event}.",
    "event_bracket_delete": "uSync staff deleted the bracket for {event}.",
    "event_entrant_add": "uSync staff added an entrant to {event}.",
    "event_entrant_edit": "uSync staff edited an entrant in {event}.",
    "event_entrant_remove": "uSync staff removed an entrant from {event}.",
    "event_draft_save": "uSync staff seeded the bracket for {event}.",
    "event_draft_reset": "uSync staff reset the draft bracket for {event}.",
    "event_publish": "uSync staff published the bracket for {event}.",
    "event_bracket_reset": "uSync staff reset the published bracket for {event}.",
    "event_playoff_build": "uSync staff built the playoff for {event}.",
    "event_playoff_reset": "uSync staff reset the playoff for {event}.",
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
    details: ActionDetails | None = None,
) -> None:
    """
    Audit logs the change and tells the event's owner, if the actor could only make it as staff.

    ::param action the named action that allowed it
    ::param details what the log says beyond the event, such as an edit's admin_audit.old_and_new
    """

    if await log(actor, action, target, change, db, details):
        await _tell_owner(target, change, actor.account_id, db)


async def record_edit(
    acting: ActingOnWhole, before: ActionDetails, after: ActionDetails, db: AsyncSession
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
    change: StaffChange,
    db: AsyncSession,
    details: ActionDetails | None = None,
) -> None:
    """
    record, for an event's bracket and entrants: the owner's notification links to the bracket, even
    on a listed LAN.
    """

    await _record_on(acting.event, acting, change, db, details)


async def record_created_bracket(
    acting: ActingOnWhole, bracket: BracketEvents, db: AsyncSession, details: ActionDetails
) -> None:
    """record_on_bracket, for a bracket that wasn't there yet when creating it was allowed."""

    await _record_on(bracket, acting, "event_bracket_create", db, details)


async def record_deleted_bracket(acting: ActingOn, db: AsyncSession) -> None:
    """record_on_bracket, for a listed LAN's bracket that's about to go, so it links to the LAN."""

    event = acting.event
    target = EventAndBracket(event.event, event)
    if await log(acting.actor, acting.action, target, "event_delete", db):
        await _tell_owner(
            EventAndBracket(event.event, None),
            "event_bracket_delete",
            acting.actor.account_id,
            db,
        )


def tell_of_published_reset(acting: ActingOn, db: AsyncSession) -> None:
    """record_on_bracket, for a published bracket's reset, which bracket_resets logs itself."""

    if permissions.only_as_staff(acting.actor, acting.action):
        _tell_owner_of_bracket(acting.event, "event_bracket_reset", acting.actor.account_id, db)


async def _record_on(
    bracket: BracketEvents,
    acting: ActingOn | ActingOnWhole,
    change: StaffChange,
    db: AsyncSession,
    details: ActionDetails | None,
) -> None:
    target = EventAndBracket(bracket.event, bracket)
    if await log(acting.actor, acting.action, target, change, db, details):
        _tell_owner_of_bracket(bracket, change, acting.actor.account_id, db)


async def log(
    actor: Actor,
    action: Action,
    target: EventAndBracket,
    logged_as: str,
    db: AsyncSession,
    details: ActionDetails | None = None,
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


async def _tell_owner(
    target: EventAndBracket, change: StaffChange, staff_id: str | None, db: AsyncSession
) -> None:
    """
    Nobody is told if the event has no owner, or its owner is the one who made the change.
    """

    owner = _owner_to_tell(target.event, staff_id)
    if owner is not None:
        _tell(owner, change, target.name, await about_event(target, db), db)


def _tell_owner_of_bracket(
    bracket: BracketEvents, change: StaffChange, staff_id: str | None, db: AsyncSession
) -> None:
    """_tell_owner, linking to the bracket, so not for one that's deleted."""

    owner = _owner_to_tell(bracket.event, staff_id)
    if owner is not None:
        _tell(owner, change, facts_of(bracket).name, about_bracket(bracket), db)


def _owner_to_tell(event: Events, staff_id: str | None) -> uuid.UUID | None:
    return None if str(event.user_id) == staff_id else event.user_id


def _tell(
    owner: uuid.UUID,
    change: StaffChange,
    event_name: str,
    about: NotificationData,
    db: AsyncSession,
) -> None:
    notify(
        db,
        [owner],
        "staff_changed_event",
        {**about, "summary": _TOLD[change].format(event=event_name)},
    )
