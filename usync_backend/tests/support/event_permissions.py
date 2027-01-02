"""
Worlds, roles and actions for the event permissions table (tests/test_event_permissions.py).

A world is one event, hosted or a listed LAN bracket, with everyone a role can name: its owner,
an accepted and a pending event admin, and a team of 5 (its owner, a captain, 2 players picked
when the team is entered and a player never picked). An action sets the world to the state it needs, then
makes its request as the role's account and reports what happened as an Outcome.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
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
from app.models.host_data import Events, LanEvents
from app.models.teams import TeamGames, TeamMembers, Teams
from app.models.users import Profiles, ProfileType
from tests.support.accounts import (
    Account,
    add_profile,
    create_account,
    create_staff,
    make_staff,
    turn_off_bracket_hosting,
)
from tests.support.address_search import change_address, reference_to, search_address_as_staff
from tests.support.claim_review import (
    CLAIMS,
    approve,
    reject,
    store_approved_claim,
    store_claim,
    undo,
)
from tests.support.converting import conversion_form, convert, listed_tournament, starting_values
from tests.support.event_drafts import LISTED_TOURNAMENT, publish_draft, start_draft
from tests.support.event_images import remove_event_image
from tests.support.event_issues import let_no_shows_be_reported
from tests.support.event_records import stored_event
from tests.support.fake_nominatim import CONVENTION_CENTER_ADDRESS
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    EventWithBracket,
    Team,
    add_entry,
    award,
    create_event,
    create_team,
    decisions,
    invite_event_admin,
    post_event,
    publish_bracket,
    report_result,
    rule,
    save_draft_bracket,
)
from tests.support.league_parents import post_league_parent
from tests.support.listed_brackets import (
    ListedBracket,
    add_listed_entrant,
    build_playoff,
    create_bracket,
    create_own_bracket,
    hosts_playoff_url,
    lan_entrants_url,
    playoff_url,
    proposed_playoff,
)
from tests.support.listings import autumn_league, create_league_parent
from tests.support.passes import Lan, add_tier, buy_pass, create_lan
from tests.support.responses import json_object
from tests.support.staff_listings import (
    BY_HAND,
    STAFF_LAN,
    STAFF_LEAGUE,
    edit_listing,
    find_listings,
    listing_to_edit,
    post_listing,
)
from tests.support.whole_events import DAY, staff_cancel, start_in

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
    # The team's roles. Its owner and captain aren't picked to play; its picked player and team
    # member are plain members, only the first picked. On a listed LAN bracket the team isn't
    # linked to any entrant (none are, today).
    "team_owner",
    "team_captain",
    "picked_player",
    "team_member",
    "usync_staff",
    "money_staff",
]
ROLES: tuple[Role, ...] = get_args(Role)

StaffRole = Literal["usync_staff", "money_staff"]
EntrantRole = Literal["team_owner", "team_captain", "picked_player"]


@dataclass(frozen=True)
class EnteredStaff:
    """uSync staff entered in the world's event: `role` on staff, `entered_as` in the event."""

    role: StaffRole
    entered_as: EntrantRole

    def __str__(self) -> str:
        return f"{self.role}_entered_as_{self.entered_as}"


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


@dataclass(frozen=True)
class Dropped:
    """A 2xx response to an edit that left the edited field as it was (the event stage table)."""


DROPPED = Dropped()

Outcome = Allowed | Refused | Shows | Reconciles | Dropped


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
    # players[0] owns the team, players[1] captains it; the rest are plain members, see roster.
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
    def roster(self) -> tuple[Account, ...]:
        """The players picked when the team is entered, as many as the event's team size."""

        return self.team.players[2:4]

    @property
    def picked_player(self) -> Account:
        return self.roster[0]

    @property
    def unpicked_member(self) -> Account:
        return self.team.players[4]

    @property
    def entrant_ids(self) -> list[uuid.UUID]:
        return ([self.entry_id] if self.entry_id else []) + self.rival_ids


GROUP_BEST_OF = 1
GROUPS = {"format": "groups_double_elim", "group_count": 2, "group_best_of": GROUP_BEST_OF}


async def build_world(
    client: httpx.AsyncClient,
    kind: EventKind,
    stage: Stage,
    *,
    entered: bool,
    team_size: int = 2,
    entry_fee_cents: int | None = None,
    guarantee_cents: int | None = None,
) -> World:
    if kind == "hosted":
        world = await _hosted_world(
            client, stage, entered, team_size, entry_fee_cents, guarantee_cents
        )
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
    guarantee_cents: int | None,
) -> World:
    event = await create_event(
        team_size=team_size, entry_fee_cents=entry_fee_cents, guarantee_cents=guarantee_cents
    )
    team = await create_team(players=5, captains=2)
    rivals = [await add_entry(event, await create_team(players=team_size)) for _ in range(3)]
    accepted, accepted_row, pending, pending_row = await _admins(
        client, event, event.id, event.host
    )
    world = World(
        kind="hosted",
        public_id=event.public_id,
        event_id=event.id,
        owner=event.host,
        team=team,
        accepted_admin=accepted,
        accepted_admin_row=accepted_row,
        pending_admin=pending,
        pending_admin_row=pending_row,
        entry_id=None,
        rival_ids=[rival.id for rival in rivals],
        rival_captains=[rival.team.captain for rival in rivals],
        manager=event.host,
    )
    if entered:
        world.entry_id = await _enter(event.id, team, world.roster[:team_size])
    return world


async def _listed_world(client: httpx.AsyncClient, stage: Stage) -> World:
    owner, builder = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await create_lan(owner=owner, host=owner)
    team_pass = await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    groups = stage in ("groups_finished", "playoff_built")
    created = await create_bracket(client, builder, lan, **(GROUPS if groups else {}))
    public_id = json_object(created, 201)["public_id"]
    for number in range(1, (6 if groups else 4) + 1):
        entrants = (await add_listed_entrant(client, builder, lan, f"Team {number}"))["entrants"]
    rival_ids = [uuid.UUID(entrant["id"]) for entrant in entrants]
    async with AsyncSessionLocal() as db:
        event_id = (
            await db.execute(select(BracketEvents.id).where(BracketEvents.public_id == public_id))
        ).scalar_one()
    bracket = ListedBracket(public_id, builder, [str(rival_id) for rival_id in rival_ids])
    accepted, accepted_row, pending, pending_row = await _admins(client, bracket, event_id, owner)
    return World(
        kind="listed",
        public_id=public_id,
        event_id=event_id,
        owner=owner,
        team=await create_team(players=5, captains=2),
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
    client: httpx.AsyncClient, event: EventWithBracket, event_id: uuid.UUID, owner: Account
) -> tuple[Account, uuid.UUID, Account, uuid.UUID]:
    """The owner invites 2 event admins; the first accepts."""

    accepted, pending = await create_account(), await create_account()
    for admin in (accepted, pending):
        invited = await invite_event_admin(client, event, owner, admin)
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
    manager = world.manager
    seeds = [str(entry_id) for entry_id in world.entrant_ids]
    saved = await save_draft_bracket(client, world, seeds, manager)
    assert saved.status_code == 200, saved.text
    if stage == "drafted":
        return
    published = json_object(await publish_bracket(client, world, manager))
    if stage == "no_shows_due":
        await let_no_shows_be_reported(world)
    elif stage == "decided" and world.kind == "hosted":
        # r0m0 is the team (seed 1) against the last rival (seed 4); the team wins 2-0. Each
        # side's report comes from a picked player.
        for reporter in (world.picked_player, world.rival_captains[-1]):
            reported = await report_result(client, world, reporter, "r0m0", 2, 0)
            assert reported.status_code == 200, reported.text
    elif stage == "ruled":
        await rule(client, world, "r0m0", award("a", best_of=3), manager)
        world.decision_id = (await decisions(client, world, manager))[0]["id"]
    elif stage in ("groups_finished", "playoff_built"):
        for code in published["bracket"]["matches"]:
            await rule(client, world, code, award("a", best_of=GROUP_BEST_OF), manager)
        if stage == "playoff_built":
            await build_playoff(client, world, await playoff_seeding(client, world), manager)


async def playoff_seeding(client: httpx.AsyncClient, world: World) -> dict[str, list[str]]:
    """The playoff seeding as proposed (listed), or one naming the entrants (hosted)."""

    if world.kind == "hosted":
        ids = [str(entry_id) for entry_id in world.entrant_ids]
        return {"winners": ids[:2], "losers": ids[2:]}
    return await proposed_playoff(client, world, world.manager)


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
        case "team_owner":
            return world.team.players[0]
        case "team_captain":
            return world.team.players[1]
        case "picked_player":
            return world.picked_player
        case "team_member":
            return world.unpicked_member
        case "usync_staff":
            return await create_staff(can_manage_money=False)
        case "money_staff":
            return await create_staff(can_manage_money=True)


async def add_picked_player(world: World, entry_id: uuid.UUID, player: Account) -> None:
    """Writes the player onto the entry's roster, whether or not a request could put them there."""

    async with AsyncSessionLocal.begin() as db:
        entry = await db.get_one(BracketEntries, entry_id)
        db.add(
            BracketEntryPlayers(
                event_id=world.event_id,
                entry_id=entry_id,
                team_id=entry.team_id,
                profile_id=player.profile_id,
            )
        )


async def account_for_entered_staff(world: World, staff: EnteredStaff) -> Account:
    """
    The team's account with that role, made uSync staff. A listed LAN's bracket has no entrant
    linked to an account, so one is first linked to the team, with its picked player.
    """

    if world.kind == "listed":
        async with AsyncSessionLocal.begin() as db:
            entry = await db.get_one(BracketEntries, world.rival_ids[0])
            entry.team_id = world.team.id
        await add_picked_player(world, world.rival_ids[0], world.picked_player)
    account = await account_for(world, staff.entered_as)
    await make_staff(account, can_manage_money=staff.role == "money_staff")
    return account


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
    roster = world.roster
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
        await add_picked_player(world, world.rival_ids[0], actor)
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
    await add_picked_player(world, world.entry_id, world.pending_admin)
    response = await client.post(
        f"/brackets/admin-invites/{world.pending_admin_row}",
        json={"accept": True},
        headers=actor.headers,
    )
    return outcome_of(response)


type Post = Callable[[httpx.AsyncClient, Account, str], Awaitable[httpx.Response]]


async def _post_hosted(
    client: httpx.AsyncClient, actor: Account, host_profile: str
) -> httpx.Response:
    return await post_event(client, actor, hostProfile=host_profile)


async def _post_listed(
    client: httpx.AsyncClient, actor: Account, host_profile: str
) -> httpx.Response:
    draft_id = await start_draft(client, actor, **LISTED_TOURNAMENT, hostProfile=host_profile)
    return await publish_draft(client, actor, draft_id)


async def _manage_league_parent(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await post_league_parent(client, actor))


def _post_from_owners_profile(post: Post) -> Perform:
    """The account posts a new event from the event owner's host profile."""

    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        return outcome_of(await post(client, actor, world.owner.profile_public_id))

    return perform


def _post_from_owners_other_profile(post: Post, profile_type: ProfileType) -> Perform:
    """The account posts a new event from a profile of the event owner's that isn't a host one."""

    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        profile = await add_profile(world.owner, profile_type)
        return outcome_of(await post(client, actor, profile.profile_public_id))

    return perform


def _post_with_bracket_hosting_off(post: Post) -> Perform:
    """The account posts from the event owner's host profile, whose bracket hosting is off."""

    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        await turn_off_bracket_hosting(world.owner)
        return outcome_of(await post(client, actor, world.owner.profile_public_id))

    return perform


def _create_listed_bracket(
    create: Callable[[httpx.AsyncClient, Account, Lan], Awaitable[httpx.Response]],
) -> Perform:
    """Creates the bracket of another listed LAN of the same owner, which has none yet."""

    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        lan = await create_lan(owner=world.owner, host=world.owner)
        await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
        return outcome_of(await create(client, actor, lan))

    return perform


def _playoff(method: str, url: Callable[[World], str], path: str = "") -> Perform:
    async def perform(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
        body = await playoff_seeding(client, world) if method == "POST" else None
        response = await client.request(method, url(world) + path, json=body, headers=actor.headers)
        return outcome_of(response)

    return perform


def _rival(world: World) -> str:
    return str(world.rival_ids[0])


def _roster(world: World) -> dict[str, Any]:
    return {"players": [player.profile_public_id for player in world.roster]}


async def _cancel_as_staff(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await staff_cancel(client, world.public_id, actor))


async def _whole_event_id(world: World) -> uuid.UUID:
    if world.lan is not None:
        return world.lan.event_id
    return (await stored_event(world.public_id)).id


async def _delay(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Later on the event's last day, if it has one: it can't start after that."""

    last_day = (await stored_event(world.public_id)).end_date or date(2030, 1, 1)
    return outcome_of(
        await client.post(
            f"{world.url}/delays", json={"startsAt": f"{last_day}T19:00:00Z"}, headers=actor.headers
        )
    )


def _once_started(perform: Perform) -> Perform:
    async def start_then_perform(
        client: httpx.AsyncClient, world: World, actor: Account
    ) -> Outcome:
        await start_in(await _whole_event_id(world), -DAY)
        return await perform(client, world, actor)

    return start_then_perform


async def _move_to_another_timezone(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """From Los Angeles to Columbus."""

    event_id = await _whole_event_id(world)
    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, event_id)
        event.timezone = "America/Los_Angeles"
        if world.kind == "hosted":
            # The hosted world's event is an online tournament.
            event.event_type = "lan"
            db.add(LanEvents(event_id=event_id, location="Los Angeles, CA"))
    address = CONVENTION_CENTER_ADDRESS
    reference = await reference_to(client, world.owner, address)
    return outcome_of(await change_address(client, actor, event_id, address, reference))


async def _cancel_by_event_id(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(
        await client.post(f"/events/{await _whole_event_id(world)}/cancel", headers=actor.headers)
    )


async def _change_images(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Removing an image: uploading one asks the same permission (test_changing_event_images.py)."""

    event_id = await _whole_event_id(world)
    return outcome_of(await remove_event_image(client, actor, event_id, "banner"))


async def _change_images_of_unowned(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """_change_images, once the event has no owner, as if uSync staff had posted it."""

    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(Events, await _whole_event_id(world))).user_id = None
    return await _change_images(client, world, actor)


async def _edit_listed(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    event_id = await _whole_event_id(world)
    return outcome_of(await edit_listing(client, actor, event_id, description="New text"))


async def _move_listed_start(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Later on the event's last day, as it can't start after that."""

    last_day = (await stored_event(world.public_id)).end_date
    return outcome_of(
        await edit_listing(
            client, actor, await _whole_event_id(world), startsAt=f"{last_day}T19:00:00Z"
        )
    )


async def _set_past_start(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    event_id = await _whole_event_id(world)
    return outcome_of(await edit_listing(client, actor, event_id, startsAt="2026-01-01T19:00:00Z"))


async def _verify_listed(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Once it has no host, as a host's own status counts instead."""

    event_id = await _whole_event_id(world)
    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(Events, event_id)).host_profile_id = None
    return outcome_of(await edit_listing(client, actor, event_id, verified=True))


async def _write_search_text(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    event_id = await _whole_event_id(world)
    return outcome_of(await edit_listing(client, actor, event_id, seoTitle="Halo LAN"))


async def _move_to_canada(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """In the same timezone, so its start stays."""

    place = BY_HAND | {"address": "1 Main St", "city": "Windsor", "state": "ON"}
    return outcome_of(await edit_listing(client, actor, await _whole_event_id(world), **place))


async def _move_league_between_parents(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """A league of the world's owner's."""

    league = await autumn_league(owner=world.owner)
    parent = await create_league_parent(name="Halo Leagues", game="Halo", path="/halo-leagues")
    return outcome_of(await edit_listing(client, actor, league, leagueParent=str(parent)))


async def _post_unowned(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await post_listing(client, actor, STAFF_LAN | BY_HAND))


async def _post_division(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Under another host's League Parent, which makes it theirs."""

    return await _post_division_of(await create_account("host"), client, actor)


async def _post_division_of_own_parent(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    return await _post_division_of(actor, client, actor)


async def _post_division_of(host: Account, client: httpx.AsyncClient, actor: Account) -> Outcome:
    parent = await create_league_parent(
        name="Halo Leagues", game="Halo", path="/halo-leagues", owner=host
    )
    form = STAFF_LEAGUE | {"leagueParent": str(parent)}
    return outcome_of(await post_listing(client, actor, form))


async def _see_listed_details(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await listing_to_edit(client, actor, await _whole_event_id(world)))


async def _find_listed_events(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await find_listings(client, actor, "Friday"))


async def _see_event_claims(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await client.get(CLAIMS, headers=actor.headers))


async def _approve_claim(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """Another host's claim on the world's event, which nobody owns by then."""

    claim_id = await _claim_by(await create_account("host"), world)
    return outcome_of(await approve(client, claim_id, actor))


async def _approve_own_claim(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await approve(client, await _claim_by(actor, world), actor))


async def _reject_claim(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """As _approve_claim."""

    claim_id = await _claim_by(await create_account("host"), world)
    return outcome_of(await reject(client, claim_id, actor))


async def _reject_own_claim(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await reject(client, await _claim_by(actor, world), actor))


async def _undo_claim(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    """The approval of another host's claim, which made them the owner of the world's event."""

    return await _undo_approval_of(await create_account("host"), client, world, actor)


async def _undo_own_claim(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return await _undo_approval_of(actor, client, world, actor)


async def _undo_approval_of(
    host: Account, client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    claim_id = await store_approved_claim(await _whole_event_id(world), host)
    return outcome_of(await undo(client, claim_id, actor))


async def _claim_by(host: Account, world: World) -> uuid.UUID:
    event_id = await _whole_event_id(world)
    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(Events, event_id)).user_id = None
    return await store_claim(event_id, host)


async def _search_addresses_as_staff(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    return outcome_of(await search_address_as_staff(client, actor, CONVENTION_CENTER_ADDRESS))


async def _convert(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    event_id = await _whole_event_id(world)
    return outcome_of(await convert(client, event_id, actor, conversion_form(world.owner)))


async def _convert_listed_tournament(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """Converts a listed tournament of the world's owner's."""

    event_id = await listed_tournament(client, world.owner)
    return outcome_of(await convert(client, event_id, actor, conversion_form(world.owner)))


async def _see_conversion_form(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(await starting_values(client, await _whole_event_id(world), actor))


async def _see_conversion_form_of_listed_tournament(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """As _convert_listed_tournament."""

    event_id = await listed_tournament(client, world.owner)
    return outcome_of(await starting_values(client, event_id, actor))


_delete_by_bracket = _request("DELETE", lambda world: world.url)


async def _delete_by_event_id(client: httpx.AsyncClient, world: World, actor: Account) -> Outcome:
    return outcome_of(
        await client.delete(f"/events/{await _whole_event_id(world)}", headers=actor.headers)
    )


def _once_cancelled(perform: Perform) -> Perform:
    """The owner cancels the event first."""

    async def cancel_then_perform(
        client: httpx.AsyncClient, world: World, actor: Account
    ) -> Outcome:
        cancelled = await client.post(f"{world.url}/cancel", headers=world.owner.headers)
        assert cancelled.status_code == 200, cancelled.text
        return await perform(client, world, actor)

    return cancel_then_perform


async def _cancel_as_staff_by_event_id(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    return outcome_of(await staff_cancel(client, await _whole_event_id(world), actor))


async def _cancel_as_staff_once_it_held_money(
    client: httpx.AsyncClient, world: World, actor: Account
) -> Outcome:
    """A hosted world's rivals have paid its entry fee; a listed one's LAN sells a team pass."""

    if world.kind == "listed":
        await buy_pass(
            client, world.extra["fake_stripe"], world.extra["team_pass"], team_name="Paid"
        )
    return await _cancel_as_staff(client, world, actor)


ACTIONS: dict[str, Action] = {
    # ---- managing the event ----
    "edit_best_of": Action(_request("PATCH", lambda world: world.url, lambda world: {"bestOf": 5})),
    "edit_description": Action(
        _request("PATCH", lambda world: world.url, lambda world: {"description": "Bring a mouse."})
    ),
    "open_sign_ups": Action(
        _request("PATCH", lambda world: world.url, lambda world: {"registrationOpen": True}),
        # Saving a draft closed them.
        stage="drafted",
    ),
    "edit_other_details": Action(
        _request("PATCH", lambda world: world.url, lambda world: {"prize": "A trophy"})
    ),
    "change_images": Action(_change_images),
    "change_images_of_unowned_event": Action(_change_images_of_unowned),
    "edit_listed_event": Action(_edit_listed),
    "move_listed_start": Action(_move_listed_start),
    "move_listed_start_once_started": Action(_once_started(_move_listed_start)),
    "set_past_listed_start": Action(_set_past_start),
    "verify_listed_event": Action(_verify_listed),
    "write_listed_search_text": Action(_write_search_text),
    "move_listed_lan_to_canada": Action(_move_to_canada),
    "move_league_between_parents": Action(_move_league_between_parents),
    "move_to_another_timezone": Action(_move_to_another_timezone),
    "move_to_another_timezone_once_started": Action(_once_started(_move_to_another_timezone)),
    "see_listed_details": Action(_see_listed_details),
    "delay": Action(_delay),
    "delay_once_its_lan_started": Action(_once_started(_delay)),
    "see_address": Action(_request("GET", lambda world: f"/events/{world.public_id}/address")),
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
    "post_hosted_event": Action(_post_from_owners_profile(_post_hosted)),
    "post_hosted_event_from_venue_profile": Action(
        _post_from_owners_other_profile(_post_hosted, "venue")
    ),
    "post_hosted_event_from_player_profile": Action(
        _post_from_owners_other_profile(_post_hosted, "player")
    ),
    "post_hosted_event_from_org_profile": Action(
        _post_from_owners_other_profile(_post_hosted, "org")
    ),
    "post_hosted_event_with_bracket_hosting_off": Action(
        _post_with_bracket_hosting_off(_post_hosted)
    ),
    "post_listed_event": Action(_post_from_owners_profile(_post_listed)),
    "post_listed_event_from_venue_profile": Action(
        _post_from_owners_other_profile(_post_listed, "venue")
    ),
    "post_listed_event_from_player_profile": Action(
        _post_from_owners_other_profile(_post_listed, "player")
    ),
    "post_listed_event_from_org_profile": Action(
        _post_from_owners_other_profile(_post_listed, "org")
    ),
    "post_listed_event_with_bracket_hosting_off": Action(
        _post_with_bracket_hosting_off(_post_listed)
    ),
    "manage_league_parent": Action(_manage_league_parent),
    "post_unowned_event": Action(_post_unowned),
    "give_division_to_parents_owner": Action(_post_division),
    "give_division_to_own_parent": Action(_post_division_of_own_parent),
    "search_addresses_as_staff": Action(_search_addresses_as_staff),
    "find_listed_events": Action(_find_listed_events),
    "see_event_claims": Action(_see_event_claims),
    "approve_event_claim": Action(_approve_claim),
    "approve_own_event_claim": Action(_approve_own_claim),
    "reject_event_claim": Action(_reject_claim),
    "reject_own_event_claim": Action(_reject_own_claim),
    "undo_event_claim": Action(_undo_claim),
    "undo_own_event_claim": Action(_undo_own_claim),
    "delete_event": Action(_once_cancelled(_delete_by_bracket)),
    "delete_event_by_event_id": Action(_once_cancelled(_delete_by_event_id)),
    "delete_event_before_cancelling_it": Action(_delete_by_event_id),
    "delete_listed_bracket": Action(_delete_by_bracket),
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
    "cancel_event_by_event_id": Action(_cancel_by_event_id),
    "convert_event": Action(_convert),
    "convert_listed_tournament": Action(_convert_listed_tournament),
    "see_conversion_form": Action(_see_conversion_form),
    "see_conversion_form_of_listed_tournament": Action(_see_conversion_form_of_listed_tournament),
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
            lambda world: _team_signup(world.team, list(world.roster)),
        ),
        entered=False,
    ),
    "request_auto_pay": Action(
        _request(
            "POST",
            lambda world: f"{world.url}/auto-pay-requests",
            lambda world: {
                "teamId": world.team.public_id,
                "players": [world.picked_player.profile_public_id],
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
    # ---- running a listed LAN's bracket ----
    "see_listed_bracket_entrants": Action(_request("GET", lan_entrants_url)),
    "add_listed_bracket_entrant": Action(
        _request("POST", lan_entrants_url, lambda world: {"name": "Added", "gamertags": []})
    ),
    "change_listed_bracket_entrant": Action(
        _request(
            "PATCH",
            lambda world: f"{lan_entrants_url(world)}/{_rival(world)}",
            lambda world: {"name": "New"},
        )
    ),
    "remove_listed_bracket_entrant": Action(
        _request("DELETE", lambda world: f"{lan_entrants_url(world)}/{_rival(world)}")
    ),
    "reset_published_bracket": Action(
        _request("DELETE", lambda world: f"{world.url}/bracket/published"), stage="live"
    ),
    "preview_playoff": Action(_playoff("GET", hosts_playoff_url), stage="groups_finished"),
    "check_playoff": Action(_playoff("POST", hosts_playoff_url, "/check"), stage="groups_finished"),
    "build_playoff": Action(_playoff("POST", hosts_playoff_url), stage="groups_finished"),
    "reset_playoff": Action(_playoff("DELETE", hosts_playoff_url), stage="playoff_built"),
    # ---- uSync staff's admin routes ----
    "create_listed_bracket": Action(_create_listed_bracket(create_own_bracket)),
    "staff_create_listed_bracket": Action(_create_listed_bracket(create_bracket)),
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
    "staff_cancel_event": Action(_cancel_as_staff),
    "staff_cancel_event_by_event_id": Action(_cancel_as_staff_by_event_id),
    "staff_cancel_event_that_held_money": Action(
        _cancel_as_staff_once_it_held_money, entry_fee_cents=500
    ),
    "staff_preview_playoff": Action(_playoff("GET", playoff_url), stage="groups_finished"),
    "staff_check_playoff": Action(_playoff("POST", playoff_url, "/check"), stage="groups_finished"),
    "staff_build_playoff": Action(_playoff("POST", playoff_url), stage="groups_finished"),
    "staff_reset_playoff": Action(_playoff("DELETE", playoff_url), stage="playoff_built"),
}


async def act(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    name: str,
    kind: EventKind,
    role: Role | EnteredStaff,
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
    actor = (
        await account_for_entered_staff(world, role)
        if isinstance(role, EnteredStaff)
        else await account_for(world, role)
    )
    return await action.perform(client, world, actor)
