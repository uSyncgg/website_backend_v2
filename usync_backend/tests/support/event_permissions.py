"""
Worlds, roles and actions for the event permissions table (tests/test_event_permissions.py).

A world is one event, hosted or a listed LAN bracket, with everyone a role can name: its owner,
an accepted and a pending event admin, and a team of 4 (its owner, a captain and 2 players, the
players picked when the team is entered). An action sets the world to the state it needs, then
makes its request as the role's account and reports what happened as an Outcome.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import httpx
from sqlalchemy import delete, select

from app.core.db import AsyncSessionLocal
from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEventAdmins,
    BracketEvents,
    EventIssues,
)
from app.models.games import Games
from app.models.teams import TeamGames, TeamMembers, Teams
from app.models.users import Profiles
from tests.support.accounts import Account, create_account, create_staff
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import Team, add_entry, create_event, create_team, post_event
from tests.support.listed_brackets import create_bracket
from tests.support.passes import Lan, add_tier, buy_pass, create_lan

EventKind = Literal["hosted", "listed"]
EVENT_KINDS: tuple[EventKind, ...] = get_args(EventKind)

Role = Literal[
    "stranger",
    "event_owner",
    # Shown as the event's host (events.host_profile_id is one of their profiles), not its owner.
    # Since #234 the backend only shows one of the owner's profiles on an owned event, so this is
    # written into the database: it pins that the host profile gives its account nothing.
    "shown_host",
    "accepted_event_admin",
    "pending_event_admin",
    # The team's roles. Its owner and captain aren't picked to play; its picked player is a plain
    # member. On a listed LAN bracket the team isn't linked to any entrant (none are, today).
    "team_owner",
    "team_captain",
    "picked_player",
    "usync_staff",
    "money_staff",
]
ROLES: tuple[Role, ...] = get_args(Role)


# ---- outcomes ----------------------------------------------------------------------


@dataclass(frozen=True)
class Allowed:
    """Any 2xx response."""


ALLOWED = Allowed()


@dataclass(frozen=True)
class Refused:
    status: int
    # Part of the refusal's detail, where it tells cases apart. None checks the status only.
    detail: str | None = None


@dataclass(frozen=True)
class Shows:
    """What an event view returns to the account: its canManage and isEventOwner."""

    can_manage: bool
    is_event_owner: bool


@dataclass(frozen=True)
class Reconciles:
    """Whether the account loading a listed LAN bracket's page turns new pass orders into entrants."""

    happened: bool


Outcome = Allowed | Refused | Shows | Reconciles


def row(default: Outcome, **by_role: Outcome) -> dict[Role, Outcome]:
    """Every role's outcome: `default`, except the roles named."""

    unknown = set(by_role) - set(ROLES)
    assert not unknown, f"Not roles: {unknown}"
    return {role: by_role.get(role, default) for role in ROLES}


def outcome_of(response: httpx.Response) -> Allowed | Refused:
    if response.is_success:
        return ALLOWED
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = response.text
    return Refused(response.status_code, detail if isinstance(detail, str) else str(detail))


def matches(expected: Outcome, observed: Outcome) -> bool:
    if isinstance(expected, Refused) and isinstance(observed, Refused):
        return expected.status == observed.status and (
            expected.detail is None or expected.detail in (observed.detail or "")
        )
    return expected == observed


# ---- the world ---------------------------------------------------------------------

Stage = Literal[
    "open",  # registration open (hosted), or a draft with entrants and no seeding (listed)
    "drafted",  # a draft seeding saved
    "live",  # published
    "no_shows_due",  # published, started an hour ago, and no-shows reportable at once
    "decided",  # published, and r0m0 decided by both sides' matching reports (hosted)
    "ruled",  # published, and r0m0 ruled on by a manager
    "issue_open",  # registration open, with an open help request in the event's issue queue
    "groups_finished",  # listed Groups + Double Elimination with every group match ruled on
    "playoff_built",  # that, with its playoff bracket built
]


@dataclass
class World:
    kind: EventKind
    public_id: str
    event_id: uuid.UUID
    owner: Account
    # players[0] owns the team, players[1] captains it, players[2:] are plain members.
    team: Team
    accepted_admin: Account
    accepted_admin_row: uuid.UUID
    pending_admin: Account
    pending_admin_row: uuid.UUID
    # The team's entry, when it's entered (hosted only).
    entry_id: uuid.UUID | None
    rival_ids: list[uuid.UUID]
    # Who enters each rival (hosted only).
    rival_captains: list[Account]
    # Whoever set the bracket up: the owner (hosted) or the staff who built it (listed).
    manager: Account
    lan: Lan | None = None
    issue_id: uuid.UUID | None = None
    decision_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"/brackets/{self.public_id}"

    @property
    def entrant_ids(self) -> list[uuid.UUID]:
        return ([self.entry_id] if self.entry_id else []) + self.rival_ids


GROUPS = {"format": "groups_double_elim", "group_count": 2, "group_best_of": 1}


async def build_world(
    client: httpx.AsyncClient,
    kind: EventKind,
    stage: Stage,
    *,
    entered: bool,
    team_size: int = 2,
    entry_fee_cents: int | None = None,
) -> World:
    if kind == "hosted":
        world = await _hosted_world(client, stage, entered, team_size, entry_fee_cents)
    else:
        world = await _listed_world(client, stage)
    await _reach(client, world, stage)
    return world


async def _hosted_world(
    client: httpx.AsyncClient,
    stage: Stage,
    entered: bool,
    team_size: int,
    entry_fee_cents: int | None,
) -> World:
    event = await create_event(team_size=team_size, entry_fee_cents=entry_fee_cents)
    team = await create_team(players=4, captains=2)
    entry_id = None
    if entered:
        entry_id = await _enter(event.id, team, team.players[2 : 2 + team_size])
    rivals = [await add_entry(event, await create_team(players=team_size)) for _ in range(3)]
    accepted, accepted_row, pending, pending_row = await _admins(
        client, event.public_id, event.id, event.host
    )
    return World(
        kind="hosted",
        public_id=event.public_id,
        event_id=event.id,
        owner=event.host,
        team=team,
        accepted_admin=accepted,
        accepted_admin_row=accepted_row,
        pending_admin=pending,
        pending_admin_row=pending_row,
        entry_id=entry_id,
        rival_ids=[rival.id for rival in rivals],
        rival_captains=[rival.team.captain for rival in rivals],
        manager=event.host,
    )


async def _listed_world(client: httpx.AsyncClient, stage: Stage) -> World:
    owner, builder = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await create_lan(owner=owner, host=owner)
    team_pass = await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    groups = stage in ("groups_finished", "playoff_built")
    created = await create_bracket(client, builder, lan, **(GROUPS if groups else {}))
    assert created.status_code == 201, created.text
    public_id = created.json()["public_id"]
    url = f"/admin/passes/events/{lan.event_id}/bracket/entrants"
    for number in range(1, (6 if groups else 4) + 1):
        added = await client.post(
            url, json={"name": f"Team {number}", "gamertags": []}, headers=builder.headers
        )
        assert added.status_code == 201, added.text
    rival_ids = [uuid.UUID(entrant["id"]) for entrant in added.json()["entrants"]]
    async with AsyncSessionLocal() as db:
        event_id = (
            await db.execute(select(BracketEvents.id).where(BracketEvents.public_id == public_id))
        ).scalar_one()
    accepted, accepted_row, pending, pending_row = await _admins(client, public_id, event_id, owner)
    return World(
        kind="listed",
        public_id=public_id,
        event_id=event_id,
        owner=owner,
        team=await create_team(players=4, captains=2),
        accepted_admin=accepted,
        accepted_admin_row=accepted_row,
        pending_admin=pending,
        pending_admin_row=pending_row,
        entry_id=None,
        rival_ids=rival_ids,
        rival_captains=[],
        manager=builder,
        lan=lan,
        extra={"team_pass": team_pass},
    )


async def _enter(event_id: uuid.UUID, team: Team, roster: tuple[Account, ...]) -> uuid.UUID:
    """Enters the team, entered by its owner, with the roster picked."""

    entry_id = uuid.uuid4()
    async with AsyncSessionLocal.begin() as db:
        db.add(
            BracketEntries(
                id=entry_id,
                event_id=event_id,
                profile_id=team.captain.profile_id,
                team_id=team.id,
                name=team.name if len(roster) > 1 else roster[0].username,
                email=team.captain.email,
            )
        )
        await db.flush()
        db.add_all(
            BracketEntryPlayers(
                event_id=event_id,
                entry_id=entry_id,
                team_id=team.id,
                profile_id=player.profile_id,
            )
            for player in roster
        )
    return entry_id


async def _admins(
    client: httpx.AsyncClient, public_id: str, event_id: uuid.UUID, owner: Account
) -> tuple[Account, uuid.UUID, Account, uuid.UUID]:
    """The owner invites 2 event admins; the first accepts."""

    accepted, pending = await create_account(), await create_account()
    for admin in (accepted, pending):
        invited = await client.post(
            f"/brackets/{public_id}/admins",
            json={"profile": admin.profile_public_id},
            headers=owner.headers,
        )
        assert invited.status_code == 200, invited.text
    accepted_row = await _admin_row(event_id, accepted)
    response = await client.post(
        f"/brackets/admin-invites/{accepted_row}", json={"accept": True}, headers=accepted.headers
    )
    assert response.status_code == 200, response.text
    return accepted, accepted_row, pending, await _admin_row(event_id, pending)


async def _admin_row(event_id: uuid.UUID, admin: Account) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(
                select(BracketEventAdmins.id)
                .where(BracketEventAdmins.event_id == event_id)
                .where(BracketEventAdmins.profile_id == admin.profile_id)
            )
        ).scalar_one()


async def _reach(client: httpx.AsyncClient, world: World, stage: Stage) -> None:
    if stage == "issue_open":
        async with AsyncSessionLocal.begin() as db:
            issue = EventIssues(id=uuid.uuid4(), event_id=world.event_id, type="admin_requested")
            db.add(issue)
        world.issue_id = issue.id
    if stage == "open" or stage == "issue_open":
        return
    if world.kind == "hosted" and stage in ("groups_finished", "playoff_built"):
        return
    manager = world.manager.headers
    seeds = {"seeds": [str(entry_id) for entry_id in world.entrant_ids]}
    saved = await client.put(f"{world.url}/bracket", json=seeds, headers=manager)
    assert saved.status_code == 200, saved.text
    if stage == "drafted":
        return
    published = await client.post(f"{world.url}/bracket/publish", headers=manager)
    assert published.status_code == 200, published.text
    if stage == "no_shows_due":
        await _let_no_shows_be_reported(world)
    elif stage == "decided" and world.kind == "hosted":
        # r0m0 is the team (seed 1) against the last rival (seed 4); the team wins 2-0.
        for reporter in (world.team.captain, world.rival_captains[-1]):
            reported = await client.post(
                f"{world.url}/matches/r0m0/reports",
                json={"scoreA": 2, "scoreB": 0},
                headers=reporter.headers,
            )
            assert reported.status_code == 200, reported.text
    elif stage == "ruled":
        award = {"action": "award", "scoreA": 2, "scoreB": 0}
        ruled = await client.post(f"{world.url}/matches/r0m0/ruling", json=award, headers=manager)
        assert ruled.status_code == 200, ruled.text
        decisions = await client.get(f"{world.url}/decisions", headers=manager)
        assert decisions.status_code == 200, decisions.text
        world.decision_id = decisions.json()[0]["id"]
    elif stage in ("groups_finished", "playoff_built"):
        for code in published.json()["bracket"]["matches"]:
            awarded = await client.post(
                f"{world.url}/matches/{code}/ruling",
                json={"action": "award", "scoreA": 1, "scoreB": 0},
                headers=manager,
            )
            assert awarded.status_code == 200, awarded.text
        if stage == "playoff_built":
            built = await client.post(
                playoff_url(world), json=await playoff_seeding(client, world), headers=manager
            )
            assert built.status_code == 200, built.text


async def _let_no_shows_be_reported(world: World) -> None:
    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(BracketEvents, world.event_id)
        event.event.starts_at = datetime.now(UTC) - timedelta(hours=1)
        event.no_show_minutes = 0


def playoff_url(world: World) -> str:
    return f"/admin/events/{world.public_id}/bracket/playoff"


async def playoff_seeding(client: httpx.AsyncClient, world: World) -> dict[str, list[str]]:
    """The playoff seeding as proposed (listed), or one naming the entrants (hosted)."""

    if world.kind == "hosted":
        ids = [str(entry_id) for entry_id in world.entrant_ids]
        return {"winners": ids[:2], "losers": ids[2:]}
    preview = await client.get(playoff_url(world), headers=world.manager.headers)
    assert preview.status_code == 200, preview.text
    return {"winners": preview.json()["winners"], "losers": preview.json()["losers"]}


# ---- roles -------------------------------------------------------------------------


async def account_for(world: World, role: Role) -> Account:
    """The account holding the role in the world, made now if nobody holds it yet."""

    match role:
        case "stranger":
            return await create_account()
        case "event_owner":
            return world.owner
        case "shown_host":
            host = await create_account("host")
            async with AsyncSessionLocal.begin() as db:
                event = await db.get_one(BracketEvents, world.event_id)
                event.event.host_profile_id = host.profile_id
            return host
        case "accepted_event_admin":
            return world.accepted_admin
        case "pending_event_admin":
            return world.pending_admin
        case "team_owner" | "team_captain" | "picked_player":
            return world.team.players[("team_owner", "team_captain", "picked_player").index(role)]
        case "usync_staff":
            return await create_staff(can_manage_money=False)
        case "money_staff":
            return await create_staff(can_manage_money=True)


# ---- actions -----------------------------------------------------------------------

Perform = Callable[[httpx.AsyncClient, World, Account], Awaitable[Outcome]]


@dataclass(frozen=True)
class Action:
    perform: Perform
    stage: Stage = "open"
    # Whether the team is entered (hosted). Off for sign-ups, so the team can enter.
    entered: bool = True
    team_size: int = 2
    entry_fee_cents: int | None = None


def _request(
    method: str, path: Callable[[World], str], body: Callable[[World], Any] | None = None
) -> Perform:
    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        response = await client.request(
            method,
            path(world),
            json=body(world) if body else None,
            headers=actor.headers,
        )
        return outcome_of(response)

    return perform


def _entrants_url(world: World) -> str:
    if world.lan is None:
        raise ValueError("Only a listed LAN bracket's world has staff entrant routes.")
    return f"/admin/passes/events/{world.lan.event_id}/bracket/entrants"


def _team_signup(team: Team | Teams, players: list[Account]) -> dict[str, Any]:
    return {
        "teamId": team.public_id,
        "players": [player.profile_public_id for player in players],
        "email": "team@example.com",
    }


async def _team_of(owner: Account, *members: Account) -> Teams:
    """A team the owner owns (and captains), with the others as plain members."""

    unique = uuid.uuid4().hex[:12]
    team = Teams(
        id=uuid.uuid4(),
        public_id=unique,
        owner_profile_id=owner.profile_id,
        name=f"team-{unique}",
        canonical_name=f"team-{unique}",
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(team)
        await db.flush()
        game = (await db.execute(select(Games.id).where(Games.key == "call_of_duty"))).scalar_one()
        db.add(TeamGames(team_id=team.id, game_id=game))
        db.add(TeamMembers(team_id=team.id, profile_id=owner.profile_id, role="captain"))
        db.add_all(
            TeamMembers(team_id=team.id, profile_id=member.profile_id, role="player")
            for member in members
        )
    return team


async def _register_own_team(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """The account enters a team it owns, playing for it."""

    mate = await create_account()
    team = await _team_of(actor, mate)
    response = await client.post(
        f"{world.url}/registration", json=_team_signup(team, [actor, mate]), headers=actor.headers
    )
    return outcome_of(response)


async def _be_picked(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Another team's owner enters it, picking the account to play."""

    captain = await create_account()
    team = await _team_of(captain, actor)
    response = await client.post(
        f"{world.url}/registration",
        json=_team_signup(team, [captain, actor]),
        headers=captain.headers,
    )
    return outcome_of(response)


async def _publish_with_player(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """The account is on the team's roster (written straight in), then the manager publishes."""

    if world.entry_id is None:
        raise ValueError("Publishing with a player needs the team entered.")
    roster = world.team.players[2:4]
    if actor not in roster:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(
                delete(BracketEntryPlayers)
                .where(BracketEntryPlayers.entry_id == world.entry_id)
                .where(BracketEntryPlayers.profile_id == roster[1].profile_id)
            )
            db.add(
                BracketEntryPlayers(
                    event_id=world.event_id,
                    entry_id=world.entry_id,
                    team_id=world.team.id,
                    profile_id=actor.profile_id,
                )
            )
    response = await client.post(f"{world.url}/bracket/publish", headers=world.manager.headers)
    return outcome_of(response)


async def _event_page(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    response = await client.get(world.url, headers=actor.headers)
    assert response.status_code == 200, response.text
    page = response.json()
    return Shows(page["canManage"], page["isEventOwner"])


async def _listed_as(client: httpx.AsyncClient, world: World, actor: Account) -> Shows | None:
    for path in ("/brackets/hosting", "/brackets/entered"):
        response = await client.get(path, headers=actor.headers)
        assert response.status_code == 200, response.text
        for event in response.json()["events"]:
            if event["id"] == world.public_id:
                return Shows(event["canManage"], event["isEventOwner"])
    return None


async def _event_lists(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """
    The event's row in the account's hosting or entered list. An account in neither (staff on a
    listed LAN bracket, whose entrants are linked to no account) is first written in as a player
    of an entrant, so the row shows.
    """

    shown = await _listed_as(client, world, actor)
    if shown is None:
        entry_id = world.rival_ids[0]
        async with AsyncSessionLocal.begin() as db:
            entry = await db.get_one(BracketEntries, entry_id)
            db.add(
                BracketEntryPlayers(
                    event_id=world.event_id,
                    entry_id=entry_id,
                    team_id=entry.team_id,
                    profile_id=actor.profile_id,
                )
            )
        shown = await _listed_as(client, world, actor)
    assert shown is not None, "The event is in neither of the account's lists."
    return shown


LATE_TEAM = "Late Team"


async def _load_listed_page(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """
    A team buys a competitor pass, then the account loads the bracket's page. Its entrants are
    read from the database: a draft's are hidden from the page for anyone not managing it.
    """

    await buy_pass(
        client, world.extra["fake_stripe"], world.extra["team_pass"], team_name=LATE_TEAM
    )
    response = await client.get(world.url, headers=actor.headers)
    assert response.status_code == 200, response.text
    async with AsyncSessionLocal() as db:
        names = (
            await db.execute(
                select(BracketEntries.name).where(BracketEntries.event_id == world.event_id)
            )
        ).scalars()
        return Reconciles(LATE_TEAM in set(names))


async def _player_profile(account: Account) -> str:
    """The public id of the account's player profile, adding one if it has none (a host)."""

    async with AsyncSessionLocal.begin() as db:
        public_id = (
            await db.execute(
                select(Profiles.public_id)
                .where(Profiles.account_id == account.id)
                .where(Profiles.type == "player")
                .limit(1)
            )
        ).scalar_one_or_none()
        if public_id is not None:
            return public_id
        unique = uuid.uuid4().hex[:12]
        db.add(
            Profiles(
                public_id=unique,
                account_id=account.id,
                type="player",
                username=unique,
                canonical_username=unique,
            )
        )
        return unique


async def _be_invited(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """The owner invites the account's player profile as an event admin."""

    response = await client.post(
        f"{world.url}/admins",
        json={"profile": await _player_profile(actor)},
        headers=world.owner.headers,
    )
    return outcome_of(response)


async def _accept_once_signed_up(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """
    The pending admin is written onto the team's roster (no request can put them there), then
    the account accepts the pending admin's invite.
    """

    if world.entry_id is None:
        raise ValueError("Signing the pending admin up needs the team entered.")
    async with AsyncSessionLocal.begin() as db:
        db.add(
            BracketEntryPlayers(
                event_id=world.event_id,
                entry_id=world.entry_id,
                team_id=world.team.id,
                profile_id=world.pending_admin.profile_id,
            )
        )
    response = await client.post(
        f"/brackets/admin-invites/{world.pending_admin_row}",
        json={"accept": True},
        headers=actor.headers,
    )
    return outcome_of(response)


async def _post_from_owners_profile(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """The account posts a new event from the event owner's host profile."""

    return outcome_of(await post_event(client, actor, hostProfile=world.owner.profile_public_id))


async def _create_listed_bracket(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """Creates the bracket of another listed LAN of the same owner, which has none yet."""

    lan = await create_lan(owner=world.owner, host=world.owner)
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    return outcome_of(await create_bracket(client, actor, lan))


async def _playoff(
    method: str, path: str, client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    body = await playoff_seeding(client, world) if method == "POST" else None
    response = await client.request(
        method, playoff_url(world) + path, json=body, headers=actor.headers
    )
    return outcome_of(response)


async def _playoff_preview(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return await _playoff("GET", "", client, world, actor)


async def _playoff_check(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return await _playoff("POST", "/check", client, world, actor)


async def _playoff_build(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return await _playoff("POST", "", client, world, actor)


async def _playoff_reset(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return await _playoff("DELETE", "", client, world, actor)


def _rival(world: World) -> str:
    return str(world.rival_ids[0])


def _roster(world: World) -> dict[str, Any]:
    return {"players": [player.profile_public_id for player in world.team.players[2:4]]}


ACTIONS: dict[str, Action] = {
    # ---- managing the event ----
    "edit_best_of": Action(_request("PATCH", lambda world: world.url, lambda world: {"bestOf": 5})),
    "edit_other_details": Action(
        _request("PATCH", lambda world: world.url, lambda world: {"prize": "A trophy"})
    ),
    "delay": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/delays",
            lambda world: {"startsAt": "2030-01-01T19:00:00Z"},
        )
    ),
    "remove_entrant": Action(
        _request("DELETE", lambda world: f"{world.url}/entrants/{_rival(world)}")
    ),
    "save_draft": Action(
        _request(
            "PUT",
            lambda world: f"{world.url}/bracket",
            lambda world: {"seeds": [str(entry_id) for entry_id in world.entrant_ids]},
        )
    ),
    "publish": Action(
        _request("POST", lambda world: f"{world.url}/bracket/publish"), stage="drafted"
    ),
    "reset_draft": Action(
        _request("DELETE", lambda world: f"{world.url}/bracket"), stage="drafted"
    ),
    "rule_on_match": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/matches/r0m0/ruling",
            lambda world: {"action": "award", "scoreA": 2, "scoreB": 0},
        ),
        stage="live",
    ),
    "see_decisions": Action(_request("GET", lambda world: f"{world.url}/decisions"), stage="ruled"),
    "revert_ruling": Action(
        _request("POST", lambda world: f"{world.url}/decisions/{world.decision_id}/revert"),
        stage="ruled",
    ),
    "see_issue_queue": Action(
        _request("GET", lambda world: f"{world.url}/issues"), stage="issue_open"
    ),
    "claim_issue": Action(
        _request("POST", lambda world: f"{world.url}/issues/{world.issue_id}/claim"),
        stage="issue_open",
    ),
    "dismiss_issue": Action(
        _request("POST", lambda world: f"{world.url}/issues/{world.issue_id}/dismiss"),
        stage="issue_open",
    ),
    "join_match_chat": Action(
        _request("POST", lambda world: f"{world.url}/matches/r0m0/chat/join"), stage="live"
    ),
    "post_event": Action(_post_from_owners_profile),
    "delete_event": Action(_request("DELETE", lambda world: world.url)),
    "invite_event_admin": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/admins",
            lambda world: {"profile": world.extra["invitee"].profile_public_id},
        )
    ),
    "remove_pending_event_admin": Action(
        _request("DELETE", lambda world: f"{world.url}/admins/{world.pending_admin_row}")
    ),
    "remove_accepted_event_admin": Action(
        _request("DELETE", lambda world: f"{world.url}/admins/{world.accepted_admin_row}")
    ),
    "cancel_event": Action(_request("POST", lambda world: f"{world.url}/cancel")),
    "accept_admin_invite": Action(
        _request(
            "POST",
            lambda world: f"/brackets/admin-invites/{world.pending_admin_row}",
            lambda world: {"accept": True},
        )
    ),
    "decline_admin_invite": Action(
        _request(
            "POST",
            lambda world: f"/brackets/admin-invites/{world.pending_admin_row}",
            lambda world: {"accept": False},
        )
    ),
    "accept_admin_invite_once_signed_up": Action(_accept_once_signed_up),
    "be_invited_as_event_admin": Action(_be_invited),
    # ---- entering and playing ----
    "register": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/registration",
            lambda world: _team_signup(world.team, list(world.team.players[2:4])),
        ),
        entered=False,
    ),
    "request_auto_pay": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/auto-pay-requests",
            lambda world: {
                "teamId": world.team.public_id,
                "players": [world.team.players[2].profile_public_id],
            },
        ),
        entered=False,
        entry_fee_cents=500,
    ),
    "set_roster": Action(
        _request("PUT", lambda world: f"{world.url}/registration/players", _roster)
    ),
    "pull_out": Action(_request("DELETE", lambda world: f"{world.url}/registration")),
    "pull_out_of_solo_event": Action(
        _request("DELETE", lambda world: f"{world.url}/registration"), team_size=1
    ),
    "report_result": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/matches/r0m0/reports",
            lambda world: {"scoreA": 2, "scoreB": 0},
        ),
        stage="live",
    ),
    "report_no_show": Action(
        _request("POST", lambda world: f"{world.url}/matches/r0m0/no-show"), stage="no_shows_due"
    ),
    "dispute_after_advancing": Action(
        _request("POST", lambda world: f"{world.url}/matches/r0m0/dispute"), stage="decided"
    ),
    "call_admin": Action(
        _request("POST", lambda world: f"{world.url}/matches/r0m0/call-admin"), stage="live"
    ),
    # ---- who can't play ----
    "register_own_team": Action(_register_own_team, entered=False),
    "be_picked_to_play": Action(_be_picked, entered=False),
    "publish_with_them_playing": Action(_publish_with_player, stage="drafted"),
    # ---- what event views show ----
    "event_page": Action(_event_page),
    "event_lists": Action(_event_lists),
    "reconcile_listed_bracket_entrants": Action(_load_listed_page),
    # ---- uSync staff's admin routes ----
    "staff_create_listed_bracket": Action(_create_listed_bracket),
    "staff_list_entrants": Action(_request("GET", _entrants_url)),
    "staff_add_entrant": Action(
        _request("POST", _entrants_url, lambda world: {"name": "Added", "gamertags": []})
    ),
    "staff_change_entrant": Action(
        _request(
            "PATCH",
            lambda world: f"{_entrants_url(world)}/{_rival(world)}",
            lambda world: {"name": "New"},
        )
    ),
    "staff_remove_entrant": Action(
        _request("DELETE", lambda world: f"{_entrants_url(world)}/{_rival(world)}")
    ),
    "staff_reset_bracket": Action(
        _request("DELETE", lambda world: f"/admin/events/{world.public_id}/bracket"), stage="live"
    ),
    "staff_cancel_event": Action(
        _request(
            "POST",
            lambda world: f"/admin/events/{world.public_id}/cancel",
            lambda world: {"reason": "The host disappeared"},
        )
    ),
    "staff_preview_playoff": Action(_playoff_preview, stage="groups_finished"),
    "staff_check_playoff": Action(_playoff_check, stage="groups_finished"),
    "staff_build_playoff": Action(_playoff_build, stage="groups_finished"),
    "staff_reset_playoff": Action(_playoff_reset, stage="playoff_built"),
}


async def act(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, name: str, kind: EventKind, role: Role
) -> Outcome:
    """Builds the action's world, then has the role's account do it."""

    action = ACTIONS[name]
    world = await build_world(
        client,
        kind,
        action.stage,
        entered=action.entered,
        team_size=action.team_size,
        entry_fee_cents=action.entry_fee_cents,
    )
    world.extra["invitee"] = await create_account()
    world.extra["fake_stripe"] = fake_stripe
    actor = await account_for(world, role)
    return await action.perform(client, world, actor)
