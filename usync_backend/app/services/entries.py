import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEntries, BracketEntryPlayers, BracketEvents, NotificationData
from app.models.teams import TeamMembers, Teams
from app.models.users import Profiles
from app.services import event_identity
from app.services.notifications import notify

# Plain entry and roster lookups, kept out of event_permissions so permission rules don't hide among
# queries. It imports no other bracket service, so they can all import it.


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
    Each entry's picked players. Players picked together share `added_at` and their ids are random,
    so they come back in no set order.
    """

    entry_ids = list(entry_ids)
    out: dict[uuid.UUID, list[tuple[BracketEntryPlayers, Profiles | None]]] = {
        entry_id: [] for entry_id in entry_ids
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

    out = await player_accounts(entries, db)
    for entry_id, leaders in (await leader_accounts(entries, db)).items():
        out[entry_id] |= leaders
    return out


async def accounts_entered(event_id: uuid.UUID, db: AsyncSession) -> set[str]:
    """Everyone who hears about any of the event's entrants (entry_accounts)."""

    accounts = await entry_accounts(await entries_of(event_id, db), db)
    return set[str]().union(*accounts.values())


async def leader_accounts(
    entries: list[BracketEntries], db: AsyncSession
) -> dict[uuid.UUID, set[str]]:
    """
    { entry_id: {account ids} } of a team entry's owner and captains, whether or not they play.
    """

    out: dict[uuid.UUID, set[str]] = {entry.id: set() for entry in entries}
    by_team: dict[uuid.UUID, list[uuid.UUID]] = {}
    for entry in entries:
        if entry.team_id:
            by_team.setdefault(entry.team_id, []).append(entry.id)
    if not by_team:
        return out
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

    out: dict[uuid.UUID, set[str]] = {entry.id: set() for entry in entries}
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


async def notify_sign_ups_closed(event: BracketEvents, db: AsyncSession) -> None:
    """
    Entrants learn seeding has started, and the owners and captains of entries still short of
    players learn those entries need players before they're dropped at publishing.
    """

    entries = await entries_of(event.id, db)
    about: NotificationData = {
        "event_id": event.public_id,
        "event_name": event_identity.facts_of(event).name,
    }
    told: set[str] = set()
    short = [entry for entry in entries if entry.status == "needs_players"]
    leaders = await leader_accounts(short, db)
    for entry in short:
        # One notice per short entry carries the seeding news too, so a leader who also plays
        # elsewhere in the event isn't told it twice.
        notify(db, leaders[entry.id], "sign_ups_closed", {**about, "team_name": entry.name})
        told |= leaders[entry.id]
    players = await player_accounts(entries, db)
    notify(db, set().union(*players.values()) - told, "sign_ups_closed", about)
