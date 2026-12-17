import uuid
from collections.abc import Iterable
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEventAdmins,
    BracketEvents,
)
from app.models.host_data import Events
from app.models.users import Profiles
from app.services.entries import entries_of, my_team_roles
from app.services.event_identity import facts_of, lock_events
from app.services.naming import account_profile_ids

# The lookups every bracket service needs, and the checks event_permissions doesn't hold yet. This
# module only reads; it imports no other bracket service, so they can all import it. Who may run,
# delete or cancel an event, and change its admins, is in event_permissions.
#
# - The profile shown as the host gives nobody access, but the host's money still goes to and from
#   its account (event_money.host_account).
# - The owner, the host's account and every invited event admin, accepted or not, can't play in the
#   event.
# - An entrant can be acted for (reporting, unregistering, picking players) by its team's current
#   owner or captain, or in a solo event also by the player - from the signed in account's own team role, never from
#   whoever happened to register the team.

my_profile_ids = account_profile_ids


async def event_by_public_id(
    public_id: str, db: AsyncSession, lock: bool = False, allow_cancelled: bool = False
) -> BracketEvents:
    """
    The event, row-locked when lock = True. Every change to an event locks it first, so a locked
    read of a cancelled or paid-out event is refused here (409): both are read-only. Cancelling
    itself passes allow_cancelled so a repeat is a no-op (a paid-out event is refused even then).
    """

    query = select(BracketEvents).where(BracketEvents.public_id == public_id)
    event = next(iter(await lock_events(query, db)), None) if lock else await db.scalar(query)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found.")
    if lock and is_cancelled(event) and not allow_cancelled:
        raise HTTPException(status_code=409, detail="This event was cancelled.")
    if lock and event.paid_out_at is not None:
        raise HTTPException(
            status_code=409, detail="This event has paid out its prizes, so it can't be changed."
        )
    return event


def is_listed_lan_bracket(event: BracketEvents) -> bool:
    """
    Whether the event only holds the bracket uSync staff build for a listed LAN's main event
    (spec #148, temporary until listed and hosted events merge). Every special case for such
    brackets goes through this or listed_lan_bracket_clause, so removing them is one grep.
    """

    return event.event.hosting == "listed"


def listed_lan_bracket_clause() -> ColumnElement[bool]:
    """is_listed_lan_bracket as a SQL condition on bracket_events, for queries."""

    return BracketEvents.event.has(Events.hosting == "listed")


def is_cancelled(event: BracketEvents) -> bool:
    """
    Whether the event's bracket is cancelled. A listed LAN can also be cancelled on its own, with no
    cancel_reason, and then its bracket still runs.
    """

    return event.event.cancel_reason is not None


def cancelled_clause() -> ColumnElement[bool]:
    """is_cancelled as a SQL condition, for queries that join Events."""

    return Events.cancel_reason.is_not(None)


def cancelled_at(event: BracketEvents) -> datetime | None:
    """When the bracket was cancelled, or None if it isn't."""

    return event.event.cancelled_at if is_cancelled(event) else None


def refuse_side_actions(event: BracketEvents) -> None:
    """
    A listed LAN's bracket is run in person by uSync staff, who enter every result. Its entrants
    have no accounts, so reporting, no-shows, disputes and match chats don't apply.
    """

    if is_listed_lan_bracket(event):
        raise HTTPException(
            status_code=403,
            detail="uSync staff enter this bracket's results, so teams can't report, dispute or chat here.",
        )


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
    The owner, the host's account and every invited event admin's (accepted or not), as they help
    run the event.
    """

    host = (
        await db.execute(
            select(Profiles.account_id).where(Profiles.id == event.event.host_profile_id)
        )
    ).scalar()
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
    return {str(a) for a in (event.event.user_id, host, *admins) if a}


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
    mine = await my_profile_ids(user_id, db)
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


async def acting_entry(
    user_id: str,
    event: BracketEvents,
    db: AsyncSession,
    among: Iterable[uuid.UUID | str | None] | None = None,
) -> BracketEntries:
    """
    The entrant the signed in account may act for in a match, or a 403: any picked player of the
    entry, or its team's owner or a captain. `among` narrows it to some entries (a match's two
    sides, or the entrant the request names): a captain can have several entries in a solo event.
    """

    entries = await entries_of(event.id, db)
    if among is not None:
        among = {str(a) for a in among if a}
        entries = [e for e in entries if str(e.id) in among]
    found = await viewer_entry(
        user_id, entries, db, solo=facts_of(event).team_size == 1, players_act=True
    )
    if not found or not found[1]:
        raise HTTPException(
            status_code=403,
            detail="Only a player in this match (or the team's owner or captain) can do that.",
        )
    return found[0]
