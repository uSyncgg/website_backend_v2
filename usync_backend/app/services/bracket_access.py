import uuid
from collections.abc import Iterable
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin import Admins
from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEventAdmins,
    BracketEvents,
)
from app.models.host_data import Events
from app.models.teams import TeamMembers, Teams
from app.models.users import Profiles
from app.services.event_identity import facts_of, lock_events
from app.services.naming import account_profile_ids

# Who can see and do what in a bracket event, and the lookups every bracket service needs. This
# module only reads; it imports no other bracket service, so they can all import it.
#
# - The owner: the account in events.user_id. The profile shown as the host gives nobody access, but
#   the host's money still goes to and from its account (event_money.host_account).
# - Managers: the owner and accepted admins. They run the event.
# - uSync staff (the admins table) also manage the bracket of a listed LAN's main event (events
#   whose hosting is listed), and no other event. Those with money access can also delete it and
#   change its admins.
# - Staff: the owner, the host's account and every invited admin, accepted or not. Staff can't play
#   in the event.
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


def owns_event(user_id: str | None, event: BracketEvents) -> bool:
    """
    Whether the signed in account owns the event, so can do everything with it. Every owner check
    goes through this or owned_by_clause. The API sends it as `isHost`.
    """

    return user_id is not None and event.event.user_id == uuid.UUID(user_id)


def owned_by_clause(user_id: str) -> ColumnElement[bool]:
    """owns_event as a SQL condition on bracket_events, for queries."""

    return BracketEvents.event.has(Events.user_id == uuid.UUID(user_id))


async def admin_event_ids(user_id: str | None, db: AsyncSession) -> set[uuid.UUID]:
    """
    Events one of the signed in account's profiles has accepted an admin invite for.
    """

    if not user_id:
        return set()
    mine = select(Profiles.id).where(Profiles.account_id == user_id)
    return set(
        (
            await db.execute(
                select(BracketEventAdmins.event_id)
                .where(BracketEventAdmins.profile_id.in_(mine))
                .where(BracketEventAdmins.status == "accepted")
            )
        )
        .scalars()
        .all()
    )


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


def refuse_for_listed_lan_bracket(event: BracketEvents, detail: str) -> None:
    """409 with the detail for a manage endpoint a listed LAN's bracket doesn't use."""

    if is_listed_lan_bracket(event):
        raise HTTPException(status_code=409, detail=detail)


async def is_usync_staff(user_id: str | None, db: AsyncSession) -> bool:
    """Whether the signed in account is uSync staff (in the admins table)."""

    if not user_id:
        return False
    staff = await db.scalar(select(Admins.user_id).where(Admins.user_id == uuid.UUID(user_id)))
    return staff is not None


async def is_money_staff(user_id: str, db: AsyncSession) -> bool:
    """Whether the signed in account is uSync staff with money access."""

    allowed = await db.scalar(
        select(Admins.can_manage_money).where(Admins.user_id == uuid.UUID(user_id))
    )
    return allowed is True


async def manages_as_usync_staff(
    user_id: str | None, event: BracketEvents, db: AsyncSession
) -> bool:
    """uSync staff manage a listed LAN's bracket, and only that kind of event."""

    return is_listed_lan_bracket(event) and await is_usync_staff(user_id, db)


async def is_manager(user_id: str | None, event: BracketEvents, db: AsyncSession) -> bool:
    if not user_id:
        return False
    return (
        owns_event(user_id, event)
        or event.id in await admin_event_ids(user_id, db)
        or await manages_as_usync_staff(user_id, event, db)
    )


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


async def managed_event(
    user_id: str, public_id: str, db: AsyncSession, lock: bool = False
) -> BracketEvents:
    """
    An event the signed in account can manage (is_manager), or a 404 (so it doesn't
    reveal that an event someone can't manage exists in a manageable way).
    """

    event = await event_by_public_id(public_id, db, lock)
    await check_manager(user_id, event, db)
    return event


async def check_manager(user_id: str, event: BracketEvents, db: AsyncSession) -> None:
    """managed_event's check, for an event already loaded: a 404 unless the account manages it."""

    if not await is_manager(user_id, event, db):
        raise HTTPException(status_code=404, detail="Event not found.")


async def owned_event(
    user_id: str, public_id: str, db: AsyncSession, *, allow_cancelled: bool = False
) -> BracketEvents:
    """
    An event the signed in account owns (not one it's only an admin of), locked, else a 404.
    """

    event = await event_by_public_id(public_id, db, lock=True, allow_cancelled=allow_cancelled)
    if not owns_event(user_id, event):
        raise HTTPException(status_code=404, detail="Event not found.")
    return event


async def controls_event(user_id: str, event: BracketEvents, db: AsyncSession) -> bool:
    """
    Whether the signed in account may delete the event and change its admins: its owner, or for a
    listed LAN's bracket uSync staff with money access. Those staff cancel one through their own
    route, which logs it.
    """

    if owns_event(user_id, event):
        return True
    return is_listed_lan_bracket(event) and await is_money_staff(user_id, db)


async def controlled_event(user_id: str, public_id: str, db: AsyncSession) -> BracketEvents:
    """An event the signed in account controls (controls_event), locked, else a 404."""

    event = await event_by_public_id(public_id, db, lock=True)
    if not await controls_event(user_id, event, db):
        raise HTTPException(status_code=404, detail="Event not found.")
    return event


async def my_team_roles(user_id: str | None, db: AsyncSession) -> dict[uuid.UUID, str]:
    """
    { team_id: 'owner' | 'captain' | 'player' } for every team the account owns or plays on.
    """

    if not user_id:
        return {}
    mine = select(Profiles.id).where(Profiles.account_id == user_id)
    roles = {
        team_id: role
        for team_id, role in (
            await db.execute(
                select(TeamMembers.team_id, TeamMembers.role).where(
                    TeamMembers.profile_id.in_(mine)
                )
            )
        ).all()
    }
    for team_id in (
        (await db.execute(select(Teams.id).where(Teams.owner_profile_id.in_(mine)))).scalars().all()
    ):
        roles[team_id] = "owner"
    return roles


async def entries_of(
    event_id: uuid.UUID, db: AsyncSession, lock: bool = False
) -> list[BracketEntries]:
    """
    The event's entries, in registration order. Leaves out pass order entrants uSync staff
    excluded from a listed LAN's bracket: they're kept only so they can be included again, so
    seeding, publishing and the event page never see them.
    """

    query = (
        select(BracketEntries)
        .where(BracketEntries.event_id == event_id, BracketEntries.excluded.is_(False))
        .order_by(BracketEntries.registered_at, BracketEntries.id)
    )
    if lock:
        query = query.with_for_update()
    return list((await db.execute(query)).scalars().all())


async def entry_players(
    entry_ids: Iterable[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, list[tuple[BracketEntryPlayers, Profiles | None]]]:
    """
    Each entry's picked players, in the order they were picked.
    """

    entry_ids = list(entry_ids)
    out: dict[uuid.UUID, list[tuple[BracketEntryPlayers, Profiles | None]]] = {
        e: [] for e in entry_ids
    }
    if not entry_ids:
        return out
    rows = (
        await db.execute(
            select(BracketEntryPlayers, Profiles)
            .outerjoin(Profiles, Profiles.id == BracketEntryPlayers.profile_id)
            .where(BracketEntryPlayers.entry_id.in_(entry_ids))
            .order_by(BracketEntryPlayers.added_at, BracketEntryPlayers.id)
        )
    ).all()
    for player, profile in rows:
        out[player.entry_id].append((player, profile))
    return out


async def entry_accounts(
    entries: list[BracketEntries], db: AsyncSession
) -> dict[uuid.UUID, set[str]]:
    """
    { entry_id: {account ids} } - who hears about an entrant: its players, plus for a team its
    owner and captains (who run its sign-up even when not playing).
    """

    out: dict[uuid.UUID, set[str]] = {e.id: set() for e in entries}
    if not entries:
        return out
    for entry_id, account_id in (
        await db.execute(
            select(BracketEntryPlayers.entry_id, Profiles.account_id)
            .join(Profiles, Profiles.id == BracketEntryPlayers.profile_id)
            .where(BracketEntryPlayers.entry_id.in_(out))
        )
    ).all():
        out[entry_id].add(str(account_id))
    by_team: dict[uuid.UUID, list[uuid.UUID]] = {}
    for e in entries:
        if e.team_id:
            by_team.setdefault(e.team_id, []).append(e.id)
    if by_team:
        leaders = [
            *(
                await db.execute(
                    select(Teams.id, Profiles.account_id)
                    .join(Profiles, Profiles.id == Teams.owner_profile_id)
                    .where(Teams.id.in_(by_team))
                )
            ).all(),
            *(
                await db.execute(
                    select(TeamMembers.team_id, Profiles.account_id)
                    .join(Profiles, Profiles.id == TeamMembers.profile_id)
                    .where(TeamMembers.team_id.in_(by_team))
                    .where(TeamMembers.role == "captain")
                )
            ).all(),
        ]
        for team_id, account_id in leaders:
            for entry_id in by_team[team_id]:
                out[entry_id].add(str(account_id))
    return out


async def player_accounts(
    entries: list[BracketEntries], db: AsyncSession
) -> dict[uuid.UUID, set[str]]:
    """
    { entry_id: {account ids} } of only the people playing for each entry.
    """

    out: dict[uuid.UUID, set[str]] = {e.id: set() for e in entries}
    if not entries:
        return out
    for entry_id, account_id in (
        await db.execute(
            select(BracketEntryPlayers.entry_id, Profiles.account_id)
            .join(Profiles, Profiles.id == BracketEntryPlayers.profile_id)
            .where(BracketEntryPlayers.entry_id.in_(out))
        )
    ).all():
        out[entry_id].add(str(account_id))
    return out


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


async def staff_accounts(event: BracketEvents, db: AsyncSession) -> set[str]:
    """
    The owner, the host's account and every invited admin's (accepted or not). None of them can
    play.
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
