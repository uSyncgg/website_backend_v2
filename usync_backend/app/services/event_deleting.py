import uuid
from collections.abc import Collection

from sqlalchemy import NotNullable, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import Conflict, DomainError
from app.models.brackets import BracketEvents
from app.models.host_data import Events
from app.models.users import Profiles
from app.services import bracket_access as access
from app.services import event_identity, pass_holds
from app.services import event_lifecycle as lifecycle
from app.services import event_money as money
from app.services import event_permissions as permissions
from app.services.admin_audit import log_staff_action
from app.services.event_identity import EventAndBracket, facts_of
from app.services.naming import joined_names
from app.services.notifications import notify

# Deleting an event, listed or hosted, with everything in it. Only one that never held money can go,
# so the money history stays whole. The bracket uSync staff built for a listed LAN can also be
# deleted on its own.
#
# can_delete asks the same checks as the deletes, so an event page's canDelete can't disagree. So does
# deleting an account or host profile, which takes along only what its owner could delete.

HELD_MONEY = (
    "Money has been paid into this event, so it can't be deleted. Refunding it doesn't change that."
)
UNRELEASED_ORDER = (
    "Someone may still be paying for a pass to this event, so it can't be deleted yet. "
    "Try again in a while."
)


async def delete_event(
    account: LoginClaims, event_id: str, db: AsyncSession, after: AfterCommit
) -> None:
    """
    The event's owner deletes it, or uSync staff do. A staff delete is audit logged, and everyone in
    the event is told.

    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(
        account["sub"], event_id, permissions.deleting, db
    )
    target = acting.target
    await pass_holds.lock_orders(target.event.id, db)
    await _require_no_money(target, db)
    if permissions.can(acting.actor, "delete_any_event"):
        log_staff_action(
            db,
            account,
            "event_delete",
            {"event_id": target.public_id, "event_name": target.name},
        )
        notify(
            db,
            await permissions.everyone_in(target, db),
            "event_deleted",
            {"event_id": target.public_id, "event_name": target.name},
        )
    await event_identity.delete_events([target.event.id], db)
    await db.commit()
    after.listing_caches.clear()


async def delete_by_bracket(
    account: LoginClaims, public_id: str, db: AsyncSession, after: AfterCommit
) -> None:
    """delete_event by a hosted event's public id. Of a listed LAN, only the bracket goes."""

    event = await access.event_by_public_id(public_id, db)
    if not access.is_listed_lan_bracket(event):
        await delete_event(account, public_id, db, after)
        return
    acting = await permissions.event_for_action(
        account["sub"], public_id, "delete_listed_bracket", db, lock=True
    )
    await _require_no_bracket_money(acting.event, db)
    log_staff_action(
        db,
        account,
        "event_delete",
        {"event_id": public_id, "event_name": facts_of(acting.event).name},
    )
    await event_identity.delete_brackets([acting.event.id], db)
    await db.commit()


async def can_delete(actor: permissions.Actor, event: BracketEvents, db: AsyncSession) -> bool:
    """Whether delete_by_bracket would work now for the account."""

    try:
        if access.is_listed_lan_bracket(event):
            permissions.require(actor, "delete_listed_bracket")
            await lifecycle.require("delete_listed_bracket", event, db, lock=False)
            await _require_no_bracket_money(event, db)
        else:
            target = EventAndBracket(event.event, event)
            await _require_deletable(actor, target, permissions.deleting(actor), db, lock=False)
    except DomainError:
        return False
    return True


async def _require_deletable(
    actor: permissions.Actor,
    target: EventAndBracket,
    action: lifecycle.WholeEventAction,
    db: AsyncSession,
    *,
    lock: bool,
) -> None:
    """delete_event's checks, for an event and actor already loaded."""

    await permissions.require_on_whole(actor, target, action, db, lock=lock)
    await _require_no_money(target, db)


async def _require_no_money(target: EventAndBracket, db: AsyncSession) -> None:
    """Refuses an event that ever held money, or may be about to: a pass order is still open."""

    if await money.held_money([target.event.id], db):
        raise Conflict(HELD_MONEY)
    if await pass_holds.has_unreleased_order(target.event.id, db):
        raise Conflict(UNRELEASED_ORDER)


async def _require_no_bracket_money(event: BracketEvents, db: AsyncSession) -> None:
    # The LAN's passes stay with its listing, so they don't count.
    if await money.bracket_held_money(event.id, db):
        raise Conflict(HELD_MONEY)


# ---- when an account or host profile is deleted ---------------------------------------------


async def lock_events_left_by(
    user_id: str, profile_id: uuid.UUID | None, db: AsyncSession
) -> list[EventAndBracket]:
    """
    The events that lose their owner when the account, or one of its profiles, is deleted: all those
    it owns, or those that show the profile. Refused (Conflict) while any is unfinished.

    Also locks the other events showing a deleted profile, whose host Postgres clears. Call it before
    deleting the account's rows: whoever changes an event locks it first, then notifies its owner,
    so the other order could deadlock.

    ::param profile_id the profile, or None for the whole account
    """

    if profile_id is not None:
        touched = Events.host_profile_id == profile_id
    else:
        account_id = uuid.UUID(user_id)
        profiles = select(Profiles.id).where(Profiles.account_id == account_id)
        touched = or_(Events.user_id == account_id, Events.host_profile_id.in_(profiles))
    leaving = [
        target
        for target in await event_identity.lock_whole_events(touched, db)
        if permissions.owns_event(user_id, target.event)
    ]
    await _require_finished([target.event.id for target in leaving], db)
    return leaving


async def _require_finished(event_ids: Collection[uuid.UUID], db: AsyncSession) -> None:
    names = await db.scalars(
        select(NotNullable(Events.name))
        .where(Events.id.in_(event_ids), lifecycle.unfinished_clause())
        .order_by(Events.starts_at, Events.id)
        .limit(5)
    )
    unfinished = list(names)
    if unfinished:
        raise Conflict(
            f"You're hosting events that haven't finished: {joined_names(unfinished)}. "
            "Finish or cancel them first."
        )


async def delete_or_disown(
    user_id: str, leaving: Collection[EventAndBracket], db: AsyncSession
) -> None:
    """
    Deletes those of the events lock_events_left_by returned that their owner could delete now. The
    rest stay up without an owner, so another host can claim the listed ones; deleting the profile
    takes it off them as their host.
    """

    going: set[uuid.UUID] = set()
    for target in leaving:
        await pass_holds.lock_orders(target.event.id, db)
        if await _goes_with_owner(user_id, target, db):
            going.add(target.event.id)
    await event_identity.delete_events(going, db)
    await event_identity.remove_owner({target.event.id for target in leaving} - going, db)


async def _goes_with_owner(user_id: str, target: EventAndBracket, db: AsyncSession) -> bool:
    # The results in a listed LAN's bracket are uSync staff's, so its owner leaving can't erase them.
    if target.bracket is not None and access.is_listed_lan_bracket(target.bracket):
        return False
    actor = await permissions.actor_on_whole(user_id, target, db)
    try:
        # As its owner even if they're staff, who could delete finished events too.
        await _require_deletable(actor, target, "delete_event", db, lock=True)
    except DomainError:
        return False
    return True
