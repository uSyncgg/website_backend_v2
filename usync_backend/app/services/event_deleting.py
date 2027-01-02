import uuid
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import NotNullable, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import Conflict, DomainError
from app.models.brackets import BracketEvents
from app.models.host_data import Events
from app.models.users import Profiles
from app.services import bracket_access as access
from app.services import event_identity, pass_holds, staff_changes
from app.services import event_lifecycle as lifecycle
from app.services import event_money as money
from app.services import event_permissions as permissions
from app.services.admin_audit import log_staff_action
from app.services.claim_outcomes import OutcomeEmail, send_after_commit
from app.services.claim_settling import reject_claims_on_deleted
from app.services.event_files import EventFiles, delete_event_files
from app.services.event_identity import EventAndBracket
from app.services.naming import joined_names
from app.services.notifications import notify

# Deleting an event, listed or hosted, with everything in it. Only one that never held money can go,
# so the money history stays whole. A listed LAN's bracket can also be deleted on its own,
# by its owner too.
#
# can_delete and can_delete_whole ask the same checks as the deletes, so a canDelete can't disagree.
# So does deleting an account or host profile, which takes along only what its owner could delete.

HELD_MONEY = (
    "Money has been paid into this event, so it can't be deleted. Refunding it doesn't change that."
)
UNRELEASED_ORDER = (
    "Someone may still be paying for a pass to this event, so it can't be deleted yet. "
    "Try again in a while."
)


@dataclass(frozen=True)
class DeletedEvents:
    """
    What's left to do once deleting events has committed (follow_up).

    ::param claim_emails to the hosts whose Event Claims were waiting on them
    """

    files: EventFiles
    claim_emails: list[OutcomeEmail]


async def delete_event(
    account: LoginClaims, event_id: str, db: AsyncSession, after_commit: AfterCommit
) -> None:
    """
    The event's owner deletes it, or uSync staff do. A staff delete is audit logged, and everyone in
    the event is told.

    ::param event_id the event's own id, or a hosted event's public id. Not the public id of a listed
        LAN's bracket: deleting by that only deletes the bracket (delete_by_bracket)
    """

    target, actor = await permissions.locked_whole_event(
        account["sub"], event_id, db, by_listed_bracket=False
    )
    action = permissions.deleting(actor)
    await _require_deletable(actor, target, action, db, lock=True)
    if action == "delete_any_event":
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
    deleted = await delete_listings([target.event.id], db)
    await db.commit()
    after_commit.listing_caches.clear()
    await follow_up(deleted, after_commit)


async def delete_listings(event_ids: Collection[uuid.UUID], db: AsyncSession) -> DeletedEvents:
    """
    Deletes events, or League Parents, that the caller has locked and found deletable, and tells the
    hosts claiming them. The caller commits.
    """

    claim_emails = await reject_claims_on_deleted(event_ids, db)
    return DeletedEvents(await event_identity.delete_events(event_ids, db), claim_emails)


async def follow_up(deleted: DeletedEvents, after_commit: AfterCommit) -> None:
    """Call it once the deletes have committed."""

    send_after_commit(deleted.claim_emails, after_commit)
    await delete_event_files(deleted.files, after_commit.supabase)


async def delete_by_bracket(
    account: LoginClaims, public_id: str, db: AsyncSession, after_commit: AfterCommit
) -> None:
    """delete_event by a hosted event's public id. Of a listed LAN, only the bracket goes."""

    event = await access.event_by_public_id(public_id, db)
    if not access.is_listed_lan_bracket(event):
        await delete_event(account, public_id, db, after_commit)
        return
    acting = await permissions.event_for_action(
        account["sub"], public_id, "delete_listed_bracket", db, lock=True
    )
    await _require_no_bracket_money(acting.event, db)
    event = acting.event
    target = EventAndBracket(event.event, event)
    if await staff_changes.log(acting.actor, acting.action, target, "event_delete", db):
        await staff_changes.tell_owner(
            EventAndBracket(event.event, None), "event_bracket_delete", account["sub"], db
        )
    await event_identity.delete_brackets([event.id], db)
    await db.commit()


async def can_delete(actor: permissions.Actor, event: BracketEvents, db: AsyncSession) -> bool:
    """Whether delete_by_bracket would work now for the account."""

    try:
        if access.is_listed_lan_bracket(event):
            await permissions.require_on_bracket(
                actor, event, "delete_listed_bracket", db, lock=False
            )
            await _require_no_bracket_money(event, db)
        else:
            return await can_delete_whole(actor, EventAndBracket(event.event, event), db)
    except DomainError:
        return False
    return True


async def can_delete_whole(
    actor: permissions.Actor, target: EventAndBracket, db: AsyncSession
) -> bool:
    """Whether delete_event would work now for the account."""

    try:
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
    """
    The one rule for deleting a whole event: who may, when, and only if it never held money and
    isn't about to (a pass order is still open).

    ::param lock row-lock its bracket and pass orders, as the caller has the event, so it's still
        true when the event is deleted
    """

    await permissions.require_on_whole(actor, target, action, db, lock=lock)
    if lock:
        await pass_holds.lock_orders(target.event.id, db)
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
    user_id: str,
    profile_id: uuid.UUID | None,
    leaving: Collection[EventAndBracket],
    db: AsyncSession,
) -> DeletedEvents:
    """
    Deletes those of the events lock_events_left_by returned that their owner could delete now. The
    rest stay up without an owner, so another host can claim the listed ones; deleting the profile
    takes it off them as their host. So do the listed platforms and league parents that show it.
    The caller commits.

    ::param profile_id as lock_events_left_by. Deleting a whole account takes it off everything else
        it owns
    ::return for follow_up, once that's committed
    """

    going: set[uuid.UUID] = set()
    for target in leaving:
        # Even of those that stay: deleting the account changes their pass tiers, and releasing an
        # order locks the order before its tier.
        await pass_holds.lock_orders(target.event.id, db)
        if await _goes_with_owner(user_id, target, db):
            going.add(target.event.id)
    deleted = await delete_listings(going, db)
    await event_identity.remove_owner({target.event.id for target in leaving} - going, db)
    if profile_id is not None:
        await event_identity.remove_owner_of_platforms(uuid.UUID(user_id), profile_id, db)
    return deleted


async def _goes_with_owner(user_id: str, target: EventAndBracket, db: AsyncSession) -> bool:
    actor = await permissions.actor_on_whole(user_id, target, db)
    try:
        # As its owner even if they're staff, who could delete finished events too.
        await _require_deletable(actor, target, "delete_event", db, lock=True)
    except DomainError:
        return False
    return True
