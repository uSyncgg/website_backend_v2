import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Literal, NotRequired, TypedDict, overload

from fastapi import HTTPException
from openai import AsyncOpenAI
from pydantic import TypeAdapter, with_config
from sqlalchemy import ColumnElement, Select, and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.core import clock
from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEventAdmins,
    BracketEvents,
    BracketFormats,
    BracketMatches,
    Brackets,
    BracketSeeds,
    BracketStatus,
    DecisionAction,
    EventDelayData,
    EventIssues,
    MatchDecisions,
    MatchReports,
    NotificationData,
    Notifications,
    PaymentsData,
    RuledMatchStatus,
    SignupFormData,
)
from app.models.games import GameModes, Games, GameTitles, Rulesets
from app.models.host_data import Events, EventType
from app.models.teams import TeamGames, TeamMembers, Teams
from app.models.users import Profiles, ProfileType, UsersParent
from app.models.wallet import LedgerAccounts
from app.schemas.brackets import (
    AdminInvite,
    EventCreate,
    EventDelay,
    EventUpdate,
    MatchScore,
    Registration,
    Ruling,
)
from app.schemas.staff_passes import StaffPlayoffBuild
from app.services import bracket_access as access
from app.services import bracket_engine as engine
from app.services import bracket_sync as bsync
from app.services import event_identity, listed_brackets, lookups, match_chats, playoff_seeding
from app.services import event_issues as issues
from app.services import event_money as money
from app.services import event_permissions as permissions
from app.services import matches as play
from app.services.admin_audit import log_staff_action
from app.services.entries import (
    entries_of,
    entry_accounts,
    entry_players,
    my_team_roles,
    player_accounts,
)
from app.services.event_identity import facts_of
from app.services.naming import moderate_name, new_public_id
from app.services.notifications import notify

# Bracket hosting: events a host or venue profile runs, their sign-ups and their brackets.
#
# - Sign-ups: always a team, entered by its owner or a captain, who picks exactly the event's team
#   size in players (bracket_entry_players). In a solo event (team size 1) a team can enter several
#   of its players, one entry each; in a team event a team enters once. Every entry takes a spot
#   and there's no waitlist: a full event turns sign-ups away. A player can only be in an event
#   once, can't play two events that start at the same time, and the host and admins can't play at
#   all. The captain can change the picks until the bracket is published; then the event's roster
#   is locked. If a picked player leaves the team before that, the entry keeps its spot as
#   'needs_players' until the captain picks someone else; entries still short at publishing are
#   dropped. The team itself never freezes.
# - The team must play the event's game (team_games).
# - Bracket: a draft (seeds, previewed with the engine) the host and admins can see, then published
#   (match rows created; see bracket_sync and matches) and finally complete.
# - Only the host and admins see an unpublished bracket, the payment setup, sign-up emails and
#   answers; each entrant's own captain / player sees theirs.
# - Money (app.services.event_money): an entry fee is taken from the wallets as the entry is
#   created, in the same transaction, and refunded when the entry leaves before the bracket is
#   published (withdrawn, removed, dropped short of players, team deleted) or the event is
#   cancelled. Each Pays Own players swapped out are refunded and their replacements charged. A
#   guaranteed prize is taken from the host's wallet when sign-ups open. Money settings lock once
#   anyone signs up; an event that held money is cancelled, never deleted.
#
# Responses use the camelCase shape the frontend's bracket pages are built on (EventOut).

HOSTING_TYPES = ("host", "venue")
MAX_EVENTS_PER_HOST = 200
MAX_ADMINS = 10
PAGE_SIZE = 50
# EventCreate takes the type as text that matches a pattern, which is part of the API.
_event_type: TypeAdapter[EventType] = TypeAdapter(EventType)


class ProfileRefView(TypedDict):
    type: ProfileType
    username: str
    public_id: str
    profile_picture: str | None


class MatchReportView(TypedDict):
    scoreA: int
    scoreB: int
    at: str


MatchState = Literal["ready", "awaiting", "disputed", "no_show", "locked", "complete"]


class MatchView(TypedDict):
    """
    A match as the viewer sees it, and what they may do there.
    """

    state: MatchState
    reportedBy: list[str]
    issues: list[str]
    noShowUnlocksAt: str | None
    disputeClosesAt: str | None
    canAct: bool
    canReport: bool
    canReportNoShow: bool
    canDispute: bool
    # Only for the host, admins and the match's two sides. Reports are by entry id.
    chatId: NotRequired[str | None]
    reports: NotRequired[dict[str, MatchReportView]]


# Built by call because "pass" is a Python keyword.
EntrantView = TypedDict(
    "EntrantView",
    {
        "id": str,
        "name": str,
        "captain": str,
        "status": str,
        "registeredAt": str,
        "teamId": str | None,
        "teamName": str | None,
        "players": list[ProfileRefView],
        "roster": list[str],
        "rosterSize": int,
        # A listed LAN bracket's entrants have no team or players, only these; [] otherwise.
        "gamertags": list[str],
        # Only for the host, admins and whoever can act for the entrant.
        "email": NotRequired[str],
        "answers": NotRequired[dict[str, str]],
        "pass": NotRequired[str | None],
        "payMode": NotRequired[str | None],
        "paidPlayers": NotRequired[list[str]],
    },
)


class PlayoffStateView(TypedDict):
    built: bool
    resettable: bool


class EventBracketView(TypedDict):
    status: BracketStatus
    format: str
    seeds: list[str]
    built: bsync.BracketView
    matches: dict[str, MatchView]
    playoff: PlayoffStateView | None


class RulesetView(TypedDict):
    key: str
    name: str
    url: str


class StandingView(TypedDict):
    entrantId: str
    placement: int
    prizeCents: int | None


class EventAdminView(TypedDict):
    id: str
    status: str
    username: str
    public_id: str
    profile_picture: str | None


class PassTierView(TypedDict):
    name: str | None
    price: str | None
    capacity: str | None


# Refuses other keys, or a host's pass setup that PaymentsData can't read would be answered as this
# view, without its notification email.
@with_config(extra="forbid")
class PublicPaymentsView(TypedDict):
    enabled: bool
    tiers: list[PassTierView]


class HostedEventView(TypedDict):
    """
    A full hosted event, as its own page shows it to the viewer.
    """

    id: str
    name: str
    eventType: str
    game: str
    gameKey: str
    gameTitle: str
    gameTitleKey: str | None
    gameMode: str | None
    gameModeKey: str | None
    format: str
    formatLabel: str
    formatMinEntrants: int
    teamSize: str
    bestOf: int
    finalBestOf: int | None
    groupCount: int | None
    groupBestOf: int | None
    maxEntrants: int | None
    minEntrants: int | None
    platform: str
    restrictions: list[str]
    startsAt: str
    locationType: str
    venue: str
    entryFee: str
    prize: str
    description: str
    rules: str
    ruleset: RulesetView | None
    registrationOpen: bool
    noShowMinutes: int | None
    payments: PaymentsData | PublicPaymentsView
    signupForm: SignupFormData
    delays: list[EventDelayData]
    createdAt: str
    stage: str
    hostProfile: str | None
    host: ProfileRefView | None
    money: money.EventMoney
    standings: list[StandingView]
    entrants: list[EntrantView]
    canManage: bool
    isEventOwner: bool
    admins: list[EventAdminView]
    openIssues: int
    viewerEntrantId: str | None
    viewerCanAct: bool
    viewerActsFor: list[str]
    bracket: EventBracketView | None
    listedLan: bool


class ViewerMatchView(TypedDict):
    id: str
    opponent: str


class EventSummaryView(TypedDict):
    """
    A hosted event as the dashboard and profile cards show it.
    """

    id: str
    name: str
    eventType: str
    game: str
    gameTitle: str
    format: str
    formatLabel: str
    teamSize: str
    startsAt: str
    stage: str
    hostProfile: str | None
    maxEntrants: int | None
    entryFeeCents: int | None
    prizeFunding: str | None
    guaranteeCents: int | None
    signedUp: int
    needsPlayers: int
    pending: int
    canManage: bool
    isEventOwner: bool
    openIssues: int
    viewerEntrantId: str | None
    viewerEntrantName: str | None
    viewerMatch: ViewerMatchView | None
    winner: str | None
    viewerPlace: int | None
    viewerPrizeCents: int | None


class EventSummaryListView(TypedDict):
    events: list[EventSummaryView]
    nextCursor: str | None


class HostedEventCardView(TypedDict):
    """
    A hosted event as the public game pages list it.
    """

    id: str
    name: str
    eventType: str
    hostProfile: str | None
    hostName: str | None
    game: str
    gameTitle: str
    gameMode: str
    format: str
    formatLabel: str
    teamSize: str
    startsAt: str
    platform: str
    locationType: str
    venue: str
    entryFeeCents: int | None
    prizeFunding: str | None
    guaranteeCents: int | None
    poolCents: int
    signedUp: int
    maxEntrants: int | None
    stage: str


class HostedEventCardListView(TypedDict):
    events: list[HostedEventCardView]
    nextCursor: str | None


class AdminInviteView(TypedDict):
    id: str
    eventId: str
    eventName: str
    game: str
    startsAt: str
    host: ProfileRefView


class DecisionResultView(TypedDict):
    status: RuledMatchStatus
    scoreA: int | None
    scoreB: int | None
    winner: str | None


class DecisionView(TypedDict):
    id: str
    matchId: str
    action: DecisionAction
    by: str | None
    at: str
    before: DecisionResultView
    after: DecisionResultView
    reverted: bool
    canRevert: bool


@overload
def _iso(dt: datetime) -> str: ...
@overload
def _iso(dt: datetime | None) -> str | None: ...
def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _new_public_id() -> str:
    return new_public_id("evt-")


async def _bracket(event_id: uuid.UUID, db: AsyncSession, lock: bool = False) -> Brackets | None:
    query = select(Brackets).where(Brackets.event_id == event_id)
    if lock:
        query = query.with_for_update()
    return (await db.execute(query)).scalars().first()


def _stage(event: BracketEvents, bracket: Brackets | None) -> str:
    return _stage_of(event, bracket.status if bracket else None)


def _stage_of(event: BracketEvents, bracket_status: str | None) -> str:
    if access.is_cancelled(event):
        return "cancelled"
    if bracket_status is None:
        return "registration" if event.registration_open else "closed"
    return {"draft": "seeding", "published": "live", "complete": "complete"}[bracket_status]


def _payments_out(
    payments: PaymentsData | None, can_manage: bool
) -> PaymentsData | PublicPaymentsView:
    """
    The host and admins see the whole payment setup; everyone else only whether fees are
    collected and the passes on sale (never the host's notification email).
    """

    payments = payments or {}
    if can_manage:
        return payments or {"enabled": False}
    return {
        "enabled": bool(payments.get("enabled")),
        "tiers": [
            {"name": t.get("name"), "price": t.get("price"), "capacity": t.get("capacity")}
            for t in payments.get("tiers") or []
            if isinstance(t, dict)
        ],
    }


def _profile_ref(p: Profiles) -> ProfileRefView:
    return {
        "type": p.type,
        "username": p.username,
        "public_id": p.public_id,
        "profile_picture": p.profile_picture,
    }


# ---- the full event --------------------------------------------------------------


async def _match_views(
    event: BracketEvents,
    rows: list[BracketMatches],
    viewer: tuple[BracketEntries, bool] | None,
    can_manage: bool,
    db: AsyncSession,
) -> dict[str, MatchView]:
    """
    { match code: what the viewer sees and may do there } for every match with both sides known.
    """

    ids = [r.id for r in rows]
    reports: dict[uuid.UUID, dict[uuid.UUID, MatchReports]] = {}
    if ids:
        for report_row in (
            (await db.execute(select(MatchReports).where(MatchReports.match_id.in_(ids))))
            .scalars()
            .all()
        ):
            reports.setdefault(report_row.match_id, {})[report_row.entry_id] = report_row
    open_issues: dict[uuid.UUID | None, list[EventIssues]] = {}
    for i in (
        (
            await db.execute(
                select(EventIssues)
                .where(EventIssues.event_id == event.id)
                .where(EventIssues.status.in_(("open", "claimed")))
            )
        )
        .scalars()
        .all()
    ):
        open_issues.setdefault(i.match_id, []).append(i)
    my_disputes = set()
    if viewer:
        my_disputes = set(
            (
                await db.execute(
                    select(EventIssues.match_id)
                    .where(EventIssues.event_id == event.id)
                    .where(EventIssues.raised_by_entry_id == viewer[0].id)
                    .where(EventIssues.type == "post_advancement_dispute")
                )
            )
            .scalars()
            .all()
        )

    chat_ids = await match_chats.open_chat_ids(event.id, db)
    now = clock.now()
    out: dict[str, MatchView] = {}
    touched = {r.id for r in rows if r.status == "complete" or r.id in reports}
    for r in rows:
        if r.status not in ("ready", "complete"):
            continue
        mine = viewer is not None and viewer[0].id in (r.entry_a_id, r.entry_b_id)
        acting = viewer is not None and mine and viewer[1]
        types = {i.type for i in open_issues.get(r.id, [])}
        rep = reports.get(r.id, {})
        state: MatchState
        if r.status == "complete":
            state = "complete"
        elif r.locked:
            state = "locked"
        elif "dispute" in types:
            state = "disputed"
        elif "no_show" in types:
            state = "no_show"
        elif len(rep) == 1:
            state = "awaiting"
        else:
            state = "ready"
        unlocks = play.no_show_unlocks_at(event, r) if r.status == "ready" else None
        closes = play.dispute_closes_at(r)
        following = {f.id for f in bsync.dependents(r, rows)}
        view: MatchView = {
            "state": state,
            "reportedBy": [str(e) for e in rep],
            "issues": sorted(types),
            "noShowUnlocksAt": _iso(unlocks),
            "disputeClosesAt": _iso(closes),
            "canAct": acting,  # may report / claim a no-show / dispute this match, when the time is right
            "canReport": acting and state in ("ready", "awaiting"),
            "canReportNoShow": acting
            and state in ("ready", "awaiting")
            and unlocks is not None
            and now >= unlocks,
            "canDispute": acting
            and closes is not None
            and now <= closes
            and r.id not in my_disputes
            and not (following & touched),
        }
        if can_manage or mine:
            view["chatId"] = str(chat_ids[r.id]) if r.id in chat_ids else None
            view["reports"] = {
                str(e): {"scoreA": x.score_a, "scoreB": x.score_b, "at": _iso(x.created_at)}
                for e, x in rep.items()
            }
        out[r.code] = view
    return out


def _playoff_state(
    playoff: engine.PlayoffSeeds | None, rows: list[BracketMatches]
) -> PlayoffStateView:
    """A group stage's playoff bracket: built yet, and resettable until a playoff result."""

    played = any(r.stage != engine.GROUP_STAGE and r.status == "complete" for r in rows)
    return {"built": playoff is not None, "resettable": playoff is not None and not played}


async def _event_out(
    event: BracketEvents, user_id: str | None, db: AsyncSession
) -> HostedEventView:
    facts = event_identity.facts_of(event)
    host_profile_id = event.event.host_profile_id
    entries = await entries_of(event.id, db)
    players = await entry_players([e.id for e in entries], db)
    registrants: dict[uuid.UUID | None, Profiles] = {
        p.id: p
        for p in (
            await db.execute(
                select(Profiles).where(
                    Profiles.id.in_(
                        {host_profile_id} - {None} | {e.profile_id for e in entries if e.profile_id}
                    )
                )
            )
        )
        .scalars()
        .all()
    }
    team_ids = {e.team_id for e in entries if e.team_id}
    teams: dict[uuid.UUID | None, Teams] = (
        {
            t.id: t
            for t in (await db.execute(select(Teams).where(Teams.id.in_(team_ids)))).scalars().all()
        }
        if team_ids
        else {}
    )
    mine = await access.my_profile_ids(user_id, db)
    roles = await my_team_roles(user_id, db)
    actor = await permissions.actor_for(user_id, event, db)
    is_event_owner = "event_owner" in actor.roles
    paid = (
        await money.entry_payments_out([e.id for e in entries], db) if event.entry_fee_cents else {}
    )
    admin_rows = (
        (
            await db.execute(
                select(BracketEventAdmins, Profiles)
                .join(Profiles, Profiles.id == BracketEventAdmins.profile_id)
                .where(BracketEventAdmins.event_id == event.id)
                .order_by(BracketEventAdmins.created_at)
            )
        )
        .tuples()
        .all()
    )
    can_manage = permissions.can(actor, "manage_event")
    bracket = await _bracket(event.id, db)
    if (
        access.is_listed_lan_bracket(event)
        and not can_manage
        and (bracket is None or bracket.status == "draft")
    ):
        # Staff are still building a listed LAN's bracket: its teams show once it's published.
        entries = []
    solo = facts.team_size == 1
    viewer = await access.viewer_entry(user_id, entries, db, roles, solo=solo)
    # In matches every picked player can report and dispute, not just the owner and captains.
    match_viewer = await access.viewer_entry(
        user_id, entries, db, roles, solo=solo, players_act=True
    )
    playing = {
        x.id for x in entries for _, p in players.get(x.id, []) if p is not None and p.id in mine
    }
    # Every entrant the viewer can act for: a captain can have several in a solo event.
    acts_for = [
        str(x.id)
        for x in entries
        if (x.team_id is not None and roles.get(x.team_id) in ("owner", "captain"))
        or (solo and x.id in playing)
    ]

    entrants: list[EntrantView] = []
    for x in entries:
        picked = [p for _, p in players.get(x.id, []) if p is not None]
        registrant = registrants.get(x.profile_id)
        team = teams.get(x.team_id)
        entrant: EntrantView = {
            "id": str(x.id),
            "name": x.name,
            "captain": registrant.username if registrant else "",
            "status": x.status,
            "registeredAt": _iso(x.registered_at),
            "teamId": team.public_id if team else None,
            "teamName": team.name if team else None,
            "players": [_profile_ref(p) for p in picked],
            "roster": [p.username for p in picked],
            "rosterSize": len(picked),
            "gamertags": list(x.gamertags),
        }
        if can_manage or str(x.id) in acts_for:
            entrant.update(
                {
                    "email": x.email,
                    "answers": x.answers or {},
                    "pass": x.pass_name,
                    "payMode": x.pay_mode,
                    # Each Pays Own: the picked players who've paid (public ids). Pay for Team: everyone.
                    "paidPlayers": [
                        p.public_id
                        for p in picked
                        if paid.get(x.id) == "team" or p.id in (paid.get(x.id) or [])
                    ]
                    if x.pay_mode
                    else [],
                }
            )
        entrants.append(entrant)

    bracket_out: EventBracketView | None = None
    if bracket and (can_manage or bracket.status != "draft"):
        seeds = await bsync.seeds_of(bracket, db)
        rows = await bsync.match_rows(bracket, db) if bracket.status != "draft" else []
        playoff = await bsync.playoff_seeds_of(bracket, db)
        bracket_out = {
            "status": bracket.status,
            "format": bracket.format,
            "seeds": seeds,
            "built": bsync.built_with_rows(bracket.format, seeds, rows, event.group_count, playoff),
            "matches": await _match_views(event, rows, match_viewer, can_manage, db)
            if rows
            else {},
            "playoff": _playoff_state(playoff, rows)
            if engine.has_group_stage(bracket.format)
            else None,
        }

    game = await db.get_one(Games, facts.game_id)
    fmt = await lookups.bracket_format(event.format, db)
    title = await db.get(GameTitles, event.game_title_id) if event.game_title_id else None
    mode = await db.get(GameModes, event.game_mode_id) if event.game_mode_id else None
    ruleset = await db.get(Rulesets, event.ruleset_id) if event.ruleset_id else None
    host = registrants.get(host_profile_id)
    return {
        "id": event.public_id,
        "name": facts.name,
        "eventType": event.event.event_type,
        "game": game.name,
        "gameKey": game.key,
        "gameTitle": title.name if title else "",
        "gameTitleKey": title.key if title else None,
        "gameMode": mode.name if mode else None,
        "gameModeKey": mode.key if mode else None,
        "format": event.format,
        "formatLabel": fmt.label,
        "formatMinEntrants": fmt.min_entrants,
        "teamSize": f"{facts.team_size}v{facts.team_size}",
        "bestOf": event.best_of,
        "finalBestOf": event.final_best_of,
        "groupCount": event.group_count,
        "groupBestOf": event.group_best_of,
        "maxEntrants": event.max_entrants,
        "minEntrants": event.min_entrants,
        "platform": event.platform,
        "restrictions": event.restrictions or [],
        "startsAt": _iso(facts.starts_at),
        "locationType": event.location_type,
        "venue": (await event_identity.venues_of([event], db))[event.id],
        "entryFee": event.entry_fee,
        "prize": event.prize,
        "description": event.event.description,
        "rules": event.rules,
        "ruleset": {"key": ruleset.key, "name": ruleset.name, "url": ruleset.url}
        if ruleset
        else None,
        "registrationOpen": event.registration_open,
        "noShowMinutes": event.no_show_minutes,
        "payments": _payments_out(event.payments, can_manage),
        "signupForm": event.signup_form or {"playerFields": [], "questions": []},
        "delays": event.delays or [],
        "createdAt": _iso(event.created_at),
        "stage": _stage(event, bracket),
        "hostProfile": host.public_id if host else None,
        "host": _profile_ref(host) if host else None,
        "money": await money.event_money_out(event, db),
        "standings": [
            {"entrantId": str(entry_id), "placement": placement, "prizeCents": prize}
            for entry_id, placement, prize in await bsync.standings_of_event(event, bracket, db)
        ],
        "entrants": entrants,
        "canManage": can_manage,
        "isEventOwner": is_event_owner,
        "admins": [
            {
                "id": str(a.id),
                "status": a.status,
                "username": p.username,
                "public_id": p.public_id,
                "profile_picture": p.profile_picture,
            }
            for a, p in admin_rows
        ]
        if can_manage
        else [],
        "openIssues": (await issues.open_counts([event.id], db)).get(event.id, 0)
        if can_manage
        else 0,
        "viewerEntrantId": str(viewer[0].id) if viewer else None,
        "viewerCanAct": bool(viewer and viewer[1]),
        "viewerActsFor": acts_for,
        "bracket": bracket_out,
        "listedLan": access.is_listed_lan_bracket(event),
    }


async def get_event(public_id: str, user_id: str | None, db: AsyncSession) -> HostedEventView:
    event = await access.event_by_public_id(public_id, db)
    # Staff load a listed LAN bracket's seeding page through here, so its entrants are reconciled
    # with paid pass orders first. Only for staff: everyone else polls this read without writing.
    actor = await permissions.actor_for(user_id, event, db)
    if actor.on_listed_lan_bracket and "usync_staff" in actor.roles:
        for locked in await event_identity.lock_events(
            select(BracketEvents).where(BracketEvents.id == event.id), db
        ):
            await listed_brackets.reconcile_entrants(locked, db)
        await db.commit()
    return await _event_out(event, user_id, db)


# ---- lists: summaries, a page at a time ------------------------------------------


def _cursor(event: BracketEvents) -> str:
    return f"{_iso(event_identity.facts_of(event).starts_at)}|{event.id}"


def _after(cursor: str | None) -> ColumnElement[bool] | None:
    """
    Keyset paging on (starts_at, id), latest first: the next page starts strictly after the last
    row of the previous one, so pages never repeat or skip rows when events are added.
    """

    if not cursor:
        return None
    try:
        at_text, id_text = cursor.split("|", 1)
        at, eid = datetime.fromisoformat(at_text), uuid.UUID(id_text)
    except ValueError:
        raise HTTPException(status_code=422, detail="Bad cursor.")
    return or_(Events.starts_at < at, and_(Events.starts_at == at, BracketEvents.id < eid))


def _with_events[*Columns](query: Select[tuple[*Columns]]) -> Select[tuple[*Columns]]:
    """
    Joins a query on BracketEvents to Events, so it can filter and sort on the shared facts, and
    loads each bracket's event from that join instead of a second one.
    """

    return query.join(BracketEvents.event).options(contains_eager(BracketEvents.event))


async def _page(
    condition: ColumnElement[bool],
    user_id: str | None,
    db: AsyncSession,
    cursor: str | None,
    limit: int,
) -> EventSummaryListView:
    """::param condition which events, as a condition on BracketEvents, Events or both"""

    limit = max(1, min(limit, PAGE_SIZE))
    query = _with_events(select(BracketEvents)).where(condition)
    after = _after(cursor)
    if after is not None:
        query = query.where(after)
    events = list(
        (
            await db.execute(
                query.order_by(Events.starts_at.desc(), BracketEvents.id.desc()).limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    more = len(events) > limit
    events = events[:limit]
    return {
        "events": await _summaries(events, user_id, db),
        "nextCursor": _cursor(events[-1]) if more and events else None,
    }


async def _summaries(
    events: list[BracketEvents], user_id: str | None, db: AsyncSession
) -> list[EventSummaryView]:
    """
    What the dashboard and profile cards show: counts, stage, and the viewer's entrant and match.
    Finished events name the winner and the viewer's place (and prize) from the stored standings.
    """

    if not events:
        return []
    ids = [e.id for e in events]
    games = dict((await db.execute(select(Games.id, Games.name))).tuples().all())
    format_labels = dict(
        (await db.execute(select(BracketFormats.key, BracketFormats.label))).tuples().all()
    )
    title_ids = {e.game_title_id for e in events} - {None}
    titles: dict[int | None, str] = (
        dict(
            (
                await db.execute(
                    select(GameTitles.id, GameTitles.name).where(GameTitles.id.in_(title_ids))
                )
            )
            .tuples()
            .all()
        )
        if title_ids
        else {}
    )
    counts: dict[uuid.UUID, dict[str, int]] = {}
    for event_id, status, n in (
        (
            await db.execute(
                select(BracketEntries.event_id, BracketEntries.status, func.count())
                .where(BracketEntries.event_id.in_(ids))
                .group_by(BracketEntries.event_id, BracketEntries.status)
            )
        )
        .tuples()
        .all()
    ):
        counts.setdefault(event_id, {})[status] = n
    brackets = {
        b.event_id: b
        for b in (await db.execute(select(Brackets).where(Brackets.event_id.in_(ids))))
        .scalars()
        .all()
    }
    actors = await permissions.actors_for(user_id, events, db)
    roles = await my_team_roles(user_id, db)
    open_counts = await issues.open_counts(ids, db)
    hosts: dict[uuid.UUID | None, str] = dict(
        (
            await db.execute(
                select(Profiles.id, Profiles.public_id).where(
                    Profiles.id.in_({e.event.host_profile_id for e in events} - {None})
                )
            )
        )
        .tuples()
        .all()
    )

    out: list[EventSummaryView] = []
    for event in events:
        facts = event_identity.facts_of(event)
        host_profile_id = event.event.host_profile_id
        bracket = brackets.get(event.id)
        actor = actors[event.id]
        is_event_owner = "event_owner" in actor.roles
        can_manage = permissions.can(actor, "manage_event")
        entries = await entries_of(event.id, db) if user_id else []
        viewer = (
            await access.viewer_entry(user_id, entries, db, roles, solo=facts.team_size == 1)
            if entries
            else None
        )
        viewer_match: ViewerMatchView | None = None
        winner, place, prize = None, None, None
        if bracket and bracket.status != "draft":
            if viewer:
                m = (
                    (
                        await db.execute(
                            select(BracketMatches)
                            .where(BracketMatches.bracket_id == bracket.id)
                            .where(BracketMatches.status == "ready")
                            .where(
                                or_(
                                    BracketMatches.entry_a_id == viewer[0].id,
                                    BracketMatches.entry_b_id == viewer[0].id,
                                )
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if m:
                    other = m.entry_b_id if m.entry_a_id == viewer[0].id else m.entry_a_id
                    viewer_match = {
                        "id": m.code,
                        "opponent": next((e.name for e in entries if e.id == other), "TBD"),
                    }
            if bracket.status == "complete":
                standings = await bsync.standings_of_event(event, bracket, db)
                names = dict(
                    (
                        await db.execute(
                            select(BracketEntries.id, BracketEntries.name).where(
                                BracketEntries.event_id == event.id
                            )
                        )
                    )
                    .tuples()
                    .all()
                )
                winner = names.get(standings[0][0]) if standings else None
                if viewer:
                    mine_row = next((r for r in standings if r[0] == viewer[0].id), None)
                    place = mine_row[1] if mine_row else None
                    prize = mine_row[2] if mine_row else None
        out.append(
            {
                "id": event.public_id,
                "name": facts.name,
                "eventType": event.event.event_type,
                "game": games.get(facts.game_id, ""),
                "gameTitle": titles.get(event.game_title_id, ""),
                "format": event.format,
                "formatLabel": format_labels.get(event.format, event.format),
                "teamSize": f"{facts.team_size}v{facts.team_size}",
                "startsAt": _iso(facts.starts_at),
                "stage": _stage(event, bracket),
                "hostProfile": hosts.get(host_profile_id),
                "maxEntrants": event.max_entrants,
                "entryFeeCents": event.entry_fee_cents,
                "prizeFunding": event.prize_funding,
                "guaranteeCents": event.guarantee_cents,
                "signedUp": counts.get(event.id, {}).get("signed_up", 0),
                "needsPlayers": counts.get(event.id, {}).get("needs_players", 0),
                # Old name for needsPlayers, kept until the frontend stops reading it.
                "pending": counts.get(event.id, {}).get("needs_players", 0),
                "canManage": can_manage,
                "isEventOwner": is_event_owner,
                "openIssues": open_counts.get(event.id, 0) if can_manage else 0,
                "viewerEntrantId": str(viewer[0].id) if viewer else None,
                "viewerEntrantName": viewer[0].name if viewer else None,
                "viewerMatch": viewer_match,
                "winner": winner,
                "viewerPlace": place,
                "viewerPrizeCents": prize,
            }
        )
    return out


async def hosting_events(
    user_id: str, db: AsyncSession, cursor: str | None = None, limit: int = PAGE_SIZE
) -> EventSummaryListView:
    """
    Events the signed in account owns or is an admin of, latest start first.
    """

    admin_of = await permissions.admin_event_ids(user_id, db)
    condition = permissions.owned_by_clause(user_id)
    if admin_of:
        condition = condition | BracketEvents.id.in_(admin_of)
    return await _page(condition, user_id, db, cursor, limit)


async def entered_events(
    user_id: str, db: AsyncSession, cursor: str | None = None, limit: int = PAGE_SIZE
) -> EventSummaryListView:
    """
    Events the account is in: playing for an entrant, or owning / captaining / on a team entered.
    """

    mine = select(Profiles.id).where(Profiles.account_id == user_id)
    team_ids = list((await my_team_roles(user_id, db)).keys())
    condition: ColumnElement[bool] = BracketEntries.id.in_(
        select(BracketEntryPlayers.entry_id).where(BracketEntryPlayers.profile_id.in_(mine))
    )
    condition = condition | (BracketEntries.profile_id.in_(mine) & BracketEntries.team_id.is_(None))
    if team_ids:
        condition = condition | BracketEntries.team_id.in_(team_ids)
    return await _page(
        BracketEvents.id.in_(select(BracketEntries.event_id).where(condition)),
        user_id,
        db,
        cursor,
        limit,
    )


async def profile_events(
    public_id: str,
    user_id: str | None,
    db: AsyncSession,
    cursor: str | None = None,
    limit: int = PAGE_SIZE,
) -> EventSummaryListView:
    """
    Events a host or venue profile runs, for its public profile page. Listed LAN brackets are
    left out: they aren't hosted events, and the LAN has its own page.
    """

    host = select(Profiles.id).where(Profiles.public_id == public_id)
    shown = Events.host_profile_id.in_(host) & ~access.listed_lan_bracket_clause()
    return await _page(shown, user_id, db, cursor, limit)


# A Hosted Event whose start passed this long ago with no bracket published has been left
# behind by its host; the game pages stop listing it (it stays reachable by its link).
DISCOVER_GRACE = timedelta(hours=24)


def _after_soonest(cursor: str | None) -> ColumnElement[bool] | None:
    """
    Keyset paging on (starts_at, id), soonest first: the mirror of _after.
    """

    if not cursor:
        return None
    try:
        at_text, id_text = cursor.split("|", 1)
        at, eid = datetime.fromisoformat(at_text), uuid.UUID(id_text)
    except ValueError:
        raise HTTPException(status_code=422, detail="Bad cursor.")
    # Its own condition, not `>` or `==` inside the or_, so the index scan can start from it.
    return and_(
        Events.starts_at >= at,
        or_(Events.starts_at > at, BracketEvents.id > eid),
    )


async def discover_events(
    game_key: str,
    event_type: str,
    db: AsyncSession,
    cursor: str | None = None,
    limit: int = PAGE_SIZE,
) -> HostedEventCardListView:
    """
    The Hosted Events a game's Leagues / LANs / Tournaments page lists, soonest first: every one of
    that game and type that isn't cancelled or complete. One whose start is more than
    DISCOVER_GRACE past without a published bracket is left out.
    """

    game = await lookups.game_by_key(game_key, db)
    limit = max(1, min(limit, PAGE_SIZE))
    query = (
        _with_events(select(BracketEvents, Brackets.status))
        .outerjoin(Brackets, Brackets.event_id == BracketEvents.id)
        # ix_events_discover only holds hosted events that aren't cancelled.
        .where(
            Events.game_id == game.id,
            Events.event_type == event_type,
            ~access.cancelled_clause(),
            # Not a listed LAN's bracket: the game page lists the listed LAN itself.
            Events.hosting == "hosted",
        )
        .where(
            or_(
                Brackets.status == "published",
                and_(
                    or_(Brackets.id.is_(None), Brackets.status == "draft"),
                    Events.starts_at >= clock.now() - DISCOVER_GRACE,
                ),
            )
        )
    )
    after = _after_soonest(cursor)
    if after is not None:
        query = query.where(after)
    rows = (
        (
            await db.execute(
                query.order_by(Events.starts_at.asc(), BracketEvents.id.asc()).limit(limit + 1)
            )
        )
        .tuples()
        .all()
    )
    more = len(rows) > limit
    rows = rows[:limit]
    if not rows:
        return {"events": [], "nextCursor": None}

    events = [r[0] for r in rows]
    ids = [e.id for e in events]
    format_labels = dict(
        (await db.execute(select(BracketFormats.key, BracketFormats.label))).tuples().all()
    )
    title_ids = {e.game_title_id for e in events} - {None}
    titles: dict[int | None, str] = (
        dict(
            (
                await db.execute(
                    select(GameTitles.id, GameTitles.name).where(GameTitles.id.in_(title_ids))
                )
            )
            .tuples()
            .all()
        )
        if title_ids
        else {}
    )
    mode_ids = {e.game_mode_id for e in events} - {None}
    modes: dict[int | None, str] = (
        dict(
            (
                await db.execute(
                    select(GameModes.id, GameModes.name).where(GameModes.id.in_(mode_ids))
                )
            )
            .tuples()
            .all()
        )
        if mode_ids
        else {}
    )
    host_ids = {e.event.host_profile_id for e in events} - {None}
    hosts: dict[uuid.UUID | None, tuple[str, str]] = (
        {
            pid: (public_id, username)
            for pid, public_id, username in (
                await db.execute(
                    select(Profiles.id, Profiles.public_id, Profiles.username).where(
                        Profiles.id.in_(host_ids)
                    )
                )
            )
            .tuples()
            .all()
        }
        if host_ids
        else {}
    )
    signed_up = dict(
        (
            await db.execute(
                select(BracketEntries.event_id, func.count())
                .where(BracketEntries.event_id.in_(ids), BracketEntries.status == "signed_up")
                .group_by(BracketEntries.event_id)
            )
        )
        .tuples()
        .all()
    )
    pools = dict(
        (
            await db.execute(
                select(LedgerAccounts.event_id, LedgerAccounts.balance_cents).where(
                    LedgerAccounts.event_id.in_(ids), LedgerAccounts.type == money.POOL
                )
            )
        )
        .tuples()
        .all()
    )

    venues = await event_identity.venues_of(events, db)

    out: list[HostedEventCardView] = []
    for event, bracket_status in rows:
        facts = event_identity.facts_of(event)
        host_public_id, host_name = hosts.get(event.event.host_profile_id, (None, None))
        out.append(
            {
                "id": event.public_id,
                "name": facts.name,
                "eventType": event.event.event_type,
                "hostProfile": host_public_id,
                "hostName": host_name,
                "game": game.name,
                "gameTitle": titles.get(event.game_title_id, ""),
                "gameMode": modes.get(event.game_mode_id, ""),
                "format": event.format,
                "formatLabel": format_labels.get(event.format, event.format),
                "teamSize": f"{facts.team_size}v{facts.team_size}",
                "startsAt": _iso(facts.starts_at),
                "platform": event.platform,
                "locationType": event.location_type,
                "venue": venues[event.id],
                "entryFeeCents": event.entry_fee_cents,
                "prizeFunding": event.prize_funding,
                "guaranteeCents": event.guarantee_cents,
                "poolCents": pools.get(event.id, 0),
                "signedUp": signed_up.get(event.id, 0),
                "maxEntrants": event.max_entrants,
                "stage": _stage_of(event, bracket_status),
            }
        )
    return {"events": out, "nextCursor": _cursor(events[-1]) if more else None}


# ---- host: the event --------------------------------------------------------------


def _check_limits(
    min_entrants: int | None,
    max_entrants: int | None,
    final_best_of: int | None,
    format_min: int = 2,
) -> None:
    if min_entrants is not None and max_entrants is not None and min_entrants > max_entrants:
        raise HTTPException(status_code=422, detail="The minimum can't be more than the maximum.")
    if max_entrants is not None and max_entrants < format_min:
        raise HTTPException(
            status_code=422, detail=f"This format needs at least {format_min} entrants."
        )
    if final_best_of is not None and final_best_of % 2 == 0:
        raise HTTPException(status_code=422, detail="Finals need an odd best of.")


def _check_not_blank(name: str | None) -> None:
    if not (name or "").strip():
        raise HTTPException(status_code=422, detail="Give the event a name.")


async def create_event(
    user_id: str, body: EventCreate, db: AsyncSession, openai: AsyncOpenAI | None = None
) -> HostedEventView:
    _check_not_blank(body.name)
    await moderate_name(body.name, openai, "event name")
    host = (
        (
            await db.execute(
                select(Profiles)
                .where(Profiles.public_id == body.host_profile)
                .where(Profiles.account_id == user_id)
            )
        )
        .scalars()
        .first()
    )
    if not host or host.type not in HOSTING_TYPES:
        raise HTTPException(status_code=403, detail="Post events from a host or venue profile.")
    if not host.bracket_hosting:
        raise HTTPException(
            status_code=403, detail="Bracket hosting is turned off for this profile."
        )
    count = (
        await db.execute(
            select(func.count(BracketEvents.id))
            .join(BracketEvents.event)
            .where(Events.host_profile_id == host.id)
        )
    ).scalar_one()
    if count >= MAX_EVENTS_PER_HOST:
        raise HTTPException(
            status_code=409, detail=f"A profile can have up to {MAX_EVENTS_PER_HOST} events."
        )
    if body.best_of % 2 == 0:
        raise HTTPException(status_code=422, detail="Best of has to be odd.")

    size_a, size_b = body.team_size.split("v")
    if size_a != size_b:
        raise HTTPException(status_code=422, detail="Both sides need the same team size.")
    fmt = await lookups.bracket_format(body.format, db)
    if fmt.listed_only:
        raise HTTPException(status_code=422, detail="Pick one of the bracket formats offered.")
    game, title, mode = await lookups.resolve_game(body.game, body.game_title, body.game_mode, db)
    ruleset = await lookups.resolve_ruleset(game, title, body.ruleset, db)
    _check_limits(body.min_entrants, body.max_entrants, body.final_best_of, fmt.min_entrants)
    location_type = "in_person" if body.event_type == "lan" else "online"
    if location_type == "in_person" and not body.venue.strip():
        raise HTTPException(status_code=422, detail="Add where the LAN is held.")
    settings = money.money_settings(body, sells_passes=bool(body.payments.get("enabled")))

    event = BracketEvents(
        id=uuid.uuid4(),
        public_id=_new_public_id(),
        game_title_id=title.id if title else None,
        game_mode_id=mode.id if mode else None,
        ruleset_id=ruleset.id if ruleset else None,
        format=fmt.key,
        best_of=body.best_of,
        final_best_of=body.final_best_of if fmt.has_final else None,
        max_entrants=body.max_entrants,
        min_entrants=body.min_entrants,
        platform=body.platform,
        restrictions=body.restrictions,
        location_type=location_type,
        entry_fee=body.entry_fee,
        prize=body.prize.strip(),
        registration_open=body.registration_open,
        no_show_minutes=body.no_show_minutes,
        payments=body.payments,
        signup_form=body.signup_form.model_dump(by_alias=True),
        delays=[],
        platform_fee_bps=money.platform_fee_bps(),
        **settings,
    )
    facts = event_identity.NewEventFacts(
        owner_id=host.account_id,
        host_profile_id=host.id,
        event_type=_event_type.validate_python(body.event_type),
        name=body.name.strip(),
        game_id=game.id,
        starts_at=body.starts_at,
        team_size=int(size_a),
        description=body.description,
        venue=body.venue.strip() if location_type == "in_person" else "",
    )
    await event_identity.add_hosted_event(event, facts, db)
    for profile_public_id in dict.fromkeys(body.admins):
        await _invite_admin(event, profile_public_id, db)
    if event.registration_open:
        await money.fund_guarantee(event, db)
    await db.commit()
    return await _event_out(event, user_id, db)


# What staff may change on a listed LAN's bracket (best of only while a draft, as for any event).
# Sign-ups, money and entrants come from the listed LAN's passes, so the rest is refused.
LISTED_LAN_BRACKET_EDITS = frozenset({"best_of", "final_best_of"})


async def update_event(
    user_id: str,
    public_id: str,
    body: EventUpdate,
    db: AsyncSession,
    openai: AsyncOpenAI | None = None,
) -> HostedEventView:
    values = body.model_dump(exclude_unset=True)
    values.pop("rules", None)
    if "name" in values:
        _check_not_blank(values["name"])
        # Before taking the row lock: the moderation call is slow.
        await moderate_name(values["name"], openai, "event name")
    event = await access.event_by_public_id(public_id, db, lock=True)
    permissions.require(
        await permissions.actor_for(user_id, event, db),
        "edit_best_of" if LISTED_LAN_BRACKET_EDITS.issuperset(values) else "edit_details",
    )
    bracket = await _bracket(event.id, db)
    entries = await entries_of(event.id, db, lock=True)
    if bracket and bracket.status != "draft":
        for frozen in ("max_entrants", "min_entrants", "best_of", "final_best_of", "ruleset"):
            values.pop(frozen, None)
        if values.get("registration_open"):
            raise HTTPException(
                status_code=409, detail="The bracket is live, so sign-ups can't reopen."
            )
    fmt = await lookups.bracket_format(event.format, db)
    if "final_best_of" in values and not fmt.has_final:
        values["final_best_of"] = None
    if values.get("best_of") is not None and values["best_of"] % 2 == 0:
        raise HTTPException(status_code=422, detail="Best of has to be odd.")
    _check_limits(
        values.get("min_entrants", event.min_entrants),
        values.get("max_entrants", event.max_entrants),
        values.get("final_best_of"),
        fmt.min_entrants,
    )
    signed_up = sum(1 for e in entries if e.status == "signed_up")
    if (
        "max_entrants" in values
        and values["max_entrants"] is not None
        and values["max_entrants"] < signed_up
    ):
        raise HTTPException(
            status_code=409,
            detail=f"{signed_up} are already signed up, so the maximum can't go below {signed_up}.",
        )
    if "ruleset" in values:
        game = await db.get_one(Games, facts_of(event).game_id)
        title = await db.get(GameTitles, event.game_title_id) if event.game_title_id else None
        ruleset = await lookups.resolve_ruleset(game, title, values.pop("ruleset"), db)
        values["ruleset_id"] = ruleset.id if ruleset else None
    for field in money.MONEY_FIELDS:
        values.pop(field, None)
    if not body.model_fields_set.isdisjoint(money.MONEY_FIELDS):
        await money.check_settings_editable(event, db)
        sells_passes = bool((event.payments or {}).get("enabled"))
        values.update(money.money_settings(body, event, sells_passes=sells_passes))
    values = {
        key: value.strip() if isinstance(value, str) and key != "description" else value
        for key, value in values.items()
    }
    shared: event_identity.SharedFacts = {}
    if "name" in values:
        shared["name"] = values.pop("name")
    if "description" in values:
        shared["description"] = values.pop("description")
    if "venue" in values:
        shared["venue"] = values.pop("venue")
    await event_identity.change_facts(event, db, **shared)
    for key, value in values.items():
        setattr(event, key, value)
    await db.flush()
    if event.registration_open:
        await money.fund_guarantee(event, db)
    await _refresh_and_notify(event, entries, db)
    await db.commit()
    return await _event_out(event, user_id, db)


async def _log_if_staff(
    actor: permissions.Actor,
    event: BracketEvents,
    action: str,
    db: AsyncSession,
    player: str | None = None,
) -> None:
    """
    Writes a change only an event's owner or uSync staff can make to the admin audit log, unless
    its owner made it. The caller has checked access, and commits.

    ::param action what they did, such as "event_delete"
    ::param player whose admin role or invite it changed
    """

    if "event_owner" in actor.roles or actor.account_id is None:
        return
    user_id = actor.account_id
    email = (
        await db.execute(select(UsersParent.email).where(UsersParent.id == uuid.UUID(user_id)))
    ).scalar_one()
    details = {"event_id": event.public_id, "event_name": event_identity.facts_of(event).name}
    if player is not None:
        details["player"] = player
    log_staff_action(db, {"sub": user_id, "email": email}, action, details)


async def delete_event(user_id: str, public_id: str, db: AsyncSession) -> None:
    """
    Deletes an event that never held money. One that did is cancelled instead (cancel_event),
    so its ledger history stays; Postgres refuses the delete anyway (RESTRICT). Audit logged when
    uSync staff do it.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    actor = await permissions.actor_for(user_id, event, db)
    permissions.require(actor, "delete_event")
    if await money.has_money(event.id, db):
        raise HTTPException(
            status_code=409,
            detail="Money has been paid into this event, so it can't be deleted. Cancel it instead: everyone is refunded.",
        )
    if await event_identity.hosted_with_passes([event], db):
        raise HTTPException(
            status_code=409,
            detail="This event has passes, so it can't be deleted. Cancel it instead.",
        )
    await _log_if_staff(actor, event, "event_delete", db)
    await event_identity.delete_events([event], db)
    await db.commit()


async def cancel_event(user_id: str, public_id: str, db: AsyncSession) -> HostedEventView:
    """
    The owner calls the event off: every entry fee and the guarantee are refunded and the event is
    kept, read-only. Not once the bracket is complete (the prizes are owed by then). Repeating it
    does nothing.
    """

    event = await access.event_by_public_id(public_id, db, lock=True, allow_cancelled=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "cancel_event")
    bracket = await _bracket(event.id, db)
    if not access.is_cancelled(event) and bracket and bracket.status == "complete":
        raise HTTPException(
            status_code=409, detail="The event is finished, so it can't be cancelled."
        )
    await money.cancel(event, "host", db)
    await db.commit()
    return await _event_out(event, user_id, db)


async def admin_cancel_event(user_id: str, public_id: str, db: AsyncSession) -> BracketEvents:
    """
    uSync staff with money access: cancel and refund any event, finished or not (the route
    writes the audit log). The caller commits.
    """

    event = await access.event_by_public_id(public_id, db, lock=True, allow_cancelled=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "cancel_any_event")
    await money.cancel(event, "admin", db)
    return event


async def delay_start(
    user_id: str, public_id: str, body: EventDelay, db: AsyncSession
) -> HostedEventView:
    """
    Moves the start time and tells everyone entered.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "delay")
    event.delays = [
        *(event.delays or []),
        {
            "from": _iso(facts_of(event).starts_at),
            "to": _iso(body.starts_at),
            "reason": body.reason.strip(),
            "at": _iso(clock.now()),
        },
    ]
    await event_identity.change_facts(event, db, starts_at=body.starts_at)
    entries = await entries_of(event.id, db)
    accounts = await entry_accounts(entries, db)
    notify(
        db,
        set().union(*accounts.values()) if accounts else set(),
        "event_delayed",
        {
            "event_id": event.public_id,
            "event_name": facts_of(event).name,
            "starts_at": _iso(body.starts_at),
            "reason": body.reason.strip(),
        },
    )
    await db.commit()
    return await _event_out(event, user_id, db)


# ---- sign-ups ----------------------------------------------------------------------


def _refresh_statuses(
    entries: list[BracketEntries], picked: dict[uuid.UUID, int], team_size: int
) -> list[tuple[BracketEntries, str]]:
    """
    Signed up or needs players, from how many players each entry has picked. Every entry keeps its
    spot either way. Returns [(entry, new_status)] for the ones that moved.
    """

    changes = []
    for e in entries:
        status = "signed_up" if picked.get(e.id, 0) >= team_size else "needs_players"
        if e.status != status:
            e.status = status
            changes.append((e, status))
    return changes


async def _picked_counts(event: BracketEvents, db: AsyncSession) -> dict[uuid.UUID, int]:
    return dict(
        (
            await db.execute(
                select(BracketEntryPlayers.entry_id, func.count())
                .where(BracketEntryPlayers.event_id == event.id)
                .where(BracketEntryPlayers.profile_id.is_not(None))
                .group_by(BracketEntryPlayers.entry_id)
            )
        )
        .tuples()
        .all()
    )


async def _refresh_and_notify(
    event: BracketEvents, entries: list[BracketEntries], db: AsyncSession
) -> None:
    """
    Re-works out signed up / needs players (not once the bracket is live) and tells the entries
    that moved. The caller commits.
    """

    # A listed LAN's entrants never pick players: they stay signed up until staff take them out.
    if access.is_listed_lan_bracket(event):
        return
    bracket = await _bracket(event.id, db)
    if bracket and bracket.status != "draft":
        return
    picked = await _picked_counts(event, db)
    changes = _refresh_statuses(entries, picked, facts_of(event).team_size)
    if not changes:
        return
    accounts = await entry_accounts([e for e, _ in changes], db)
    for entry, new in changes:
        data: NotificationData = {
            "event_id": event.public_id,
            "event_name": facts_of(event).name,
            "team_name": entry.name,
        }
        if new == "signed_up":
            notify(db, accounts.get(entry.id, ()), "team_signed_up", data)
        else:
            notify(
                db,
                accounts.get(entry.id, ()),
                "team_pending",
                {**data, "have": picked.get(entry.id, 0), "need": facts_of(event).team_size},
            )


def _check_signup(event: BracketEvents, body: Registration) -> None:
    """
    The sign-up form's answers and pass, checked against what the host asked for.
    """

    form: SignupFormData = event.signup_form or {}
    fields = set(form.get("playerFields") or [])
    questions = {q.get("label"): q for q in form.get("questions") or [] if isinstance(q, dict)}
    unknown = set(body.answers) - fields - set(questions)
    if unknown:
        raise HTTPException(
            status_code=422, detail=f"Unexpected sign-up answers: {', '.join(sorted(unknown))}."
        )
    for label, q in questions.items():
        answer = body.answers.get(label, "")
        if q.get("required") and not answer:
            raise HTTPException(status_code=422, detail=f'Answer "{label}".')
        options = [o.strip() for o in (q.get("options") or "").split(",") if o.strip()]
        if q.get("type") == "select" and answer and options and answer not in options:
            raise HTTPException(status_code=422, detail=f'Pick one of the options for "{label}".')
    tiers = [
        t.get("name") for t in (event.payments or {}).get("tiers") or [] if isinstance(t, dict)
    ]
    if (event.payments or {}).get("enabled") and tiers and body.pass_name not in tiers:
        raise HTTPException(status_code=422, detail="Pick one of the passes.")


async def _check_players(
    event: BracketEvents,
    profiles: list[Profiles],
    db: AsyncSession,
    entry: BracketEntries | None = None,
) -> None:
    """
    Nobody running the event plays, nobody plays for two entrants (the unique index backs this
    up), and nobody plays two events that start at the exact same time.
    """

    cant_play = await access.accounts_that_cant_play(event, db)
    for p in profiles:
        if str(p.account_id) in cant_play:
            raise HTTPException(
                status_code=409,
                detail=f"{p.username} is helping run this event, so they can't play in it.",
            )
    ids = [p.id for p in profiles]
    if not ids:
        return
    taken_query = (
        select(Profiles.username)
        .join(BracketEntryPlayers, BracketEntryPlayers.profile_id == Profiles.id)
        .where(BracketEntryPlayers.event_id == event.id)
        .where(BracketEntryPlayers.profile_id.in_(ids))
    )
    if entry is not None:
        taken_query = taken_query.where(BracketEntryPlayers.entry_id != entry.id)
    taken = (await db.execute(taken_query)).scalars().first()
    if taken:
        raise HTTPException(status_code=409, detail=f"{taken} is already playing in this event.")
    clash = (
        await db.execute(
            select(Profiles.username, Events.name)
            .join(BracketEntryPlayers, BracketEntryPlayers.profile_id == Profiles.id)
            .join(BracketEvents, BracketEvents.id == BracketEntryPlayers.event_id)
            .join(BracketEvents.event)
            .where(BracketEntryPlayers.profile_id.in_(ids))
            .where(BracketEvents.id != event.id)
            .where(Events.starts_at == facts_of(event).starts_at)
        )
    ).first()
    if clash:
        raise HTTPException(
            status_code=409,
            detail=f"{clash[0]} is playing in {clash[1]}, which starts at the same time.",
        )


async def _team_players(
    team: Teams, public_ids: list[str], limit: int, db: AsyncSession
) -> list[Profiles]:
    if len(set(public_ids)) != len(public_ids):
        raise HTTPException(status_code=422, detail="Pick each player once.")
    if len(public_ids) > limit:
        raise HTTPException(status_code=422, detail=f"Pick up to {limit} players.")
    if not public_ids:
        return []
    rows = (
        (
            await db.execute(
                select(Profiles)
                .join(TeamMembers, TeamMembers.profile_id == Profiles.id)
                .where(TeamMembers.team_id == team.id)
                .where(Profiles.public_id.in_(public_ids))
            )
        )
        .scalars()
        .all()
    )
    if len(rows) != len(public_ids):
        raise HTTPException(status_code=422, detail=f"Pick players who are on {team.name}.")
    order = {pid: i for i, pid in enumerate(public_ids)}
    return sorted(rows, key=lambda p: order[p.public_id])


async def _entering_team(
    user_id: str, team_public_id: str | None, event: BracketEvents, db: AsyncSession
) -> tuple[Teams, uuid.UUID | None]:
    """
    The team the signed in account is entering, and the profile they enter it as: they must own or
    captain it, and it must play the event's game.
    """

    if not team_public_id:
        raise HTTPException(status_code=422, detail="Pick a team to enter.")
    team = (
        (await db.execute(select(Teams).where(Teams.public_id == team_public_id))).scalars().first()
    )
    role = (await my_team_roles(user_id, db)).get(team.id) if team else None
    if not team or role is None:
        raise HTTPException(status_code=404, detail="Team not found.")
    if role not in ("owner", "captain"):
        raise HTTPException(
            status_code=403, detail="Only the team's owner or a captain can enter it."
        )
    plays = (
        await db.execute(
            select(TeamGames.game_id)
            .where(TeamGames.team_id == team.id)
            .where(TeamGames.game_id == facts_of(event).game_id)
        )
    ).first()
    if not plays:
        game = await db.get_one(Games, facts_of(event).game_id)
        raise HTTPException(
            status_code=409,
            detail=f"{team.name} doesn't play {game.name}. Add it to the team's games to enter.",
        )
    registrant = (
        team.owner_profile_id
        if role == "owner"
        else (
            await db.execute(
                select(Profiles.id)
                .join(TeamMembers, TeamMembers.profile_id == Profiles.id)
                .where(TeamMembers.team_id == team.id)
                .where(Profiles.account_id == user_id)
            )
        ).scalar()
    )
    return team, registrant


async def _full_roster(
    team: Teams, public_ids: list[str], team_size: int, db: AsyncSession
) -> list[Profiles]:
    """
    Exactly the event's team size in players from the team, or a clear reason why not.
    """

    roster = (
        await db.execute(
            select(func.count()).select_from(TeamMembers).where(TeamMembers.team_id == team.id)
        )
    ).scalar() or 0
    if roster < team_size:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{team.name} doesn't have enough players on its roster for this event: it needs {team_size} and has {roster}."
            ),
        )
    chosen = await _team_players(team, public_ids, team_size, db)
    if len(chosen) != team_size:
        raise HTTPException(
            status_code=422,
            detail="Pick the player who'll compete."
            if team_size == 1
            else f"Pick {team_size} players.",
        )
    return chosen


async def register(
    user_id: str, public_id: str, body: Registration, db: AsyncSession
) -> HostedEventView:
    """
    A team's owner or captain enters it with a full roster. In a solo event they pick one player
    (themself or a teammate), and can enter other teammates as separate entries.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    bracket = await _bracket(event.id, db)
    # Sign-ups stay open while the host drafts the seeding; publishing rechecks the field.
    if (bracket and bracket.status != "draft") or not event.registration_open:
        raise HTTPException(status_code=409, detail="Sign-ups are closed.")
    if str(user_id) in await access.accounts_that_cant_play(event, db):
        raise HTTPException(
            status_code=409, detail="You're helping run this event, so you can't sign up for it."
        )
    _check_signup(event, body)
    team, registrant = await _entering_team(user_id, body.team_id, event, db)
    entries = await entries_of(event.id, db)
    solo = facts_of(event).team_size == 1
    if not solo and any(e.team_id == team.id for e in entries):
        raise HTTPException(
            status_code=409, detail=f"{team.name} is already entered in this event."
        )
    if event.max_entrants is not None and len(entries) >= event.max_entrants:
        raise HTTPException(status_code=409, detail="This event is currently full.")
    chosen = await _full_roster(team, body.players, facts_of(event).team_size, db)
    await _check_players(event, chosen, db)
    pay_mode = body.pay_mode if event.entry_fee_cents else None
    # Checks every payer (and locks their wallets) before anything is written.
    charges = await money.plan_charges(event, pay_mode, user_id, chosen, db)

    entry = BracketEntries(
        id=uuid.uuid4(),
        event_id=event.id,
        profile_id=registrant,
        team_id=team.id,
        name=chosen[0].username if solo else team.name,
        status="signed_up",
        email=body.email,
        answers=body.answers,
        pass_name=body.pass_name,
        pay_mode=pay_mode,
    )
    db.add(entry)
    try:
        await db.flush()
        db.add_all(
            [
                BracketEntryPlayers(
                    id=uuid.uuid4(),
                    event_id=event.id,
                    entry_id=entry.id,
                    team_id=team.id,
                    profile_id=p.id,
                )
                for p in chosen
            ]
        )
        await db.flush()
        await money.apply_charges(event, entry, charges, db)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="One of these players is already in this event."
        )
    return await _event_out(event, user_id, db)


async def request_auto_pay(
    user_id: str, public_id: str, team_public_id: str, player_ids: list[str], db: AsyncSession
) -> None:
    """
    A captain asks teammates to turn Auto-Pay on so the team can sign up with Each Pays Own. Only
    a notification: nothing is charged and nothing is held. At most once per player per event per
    day, so it can't be used to spam.
    """

    event = await access.event_by_public_id(public_id, db)
    if not event.entry_fee_cents or access.is_cancelled(event):
        raise HTTPException(status_code=409, detail="This event has no entry fee to pay.")
    team, registrant = await _entering_team(user_id, team_public_id, event, db)
    players = await _team_players(team, player_ids, 10, db)
    captain = await db.get(Profiles, registrant)
    since = clock.now() - timedelta(days=1)
    for p in players:
        if str(p.account_id) == str(user_id):
            continue
        asked = (
            await db.execute(
                select(Notifications.id)
                .where(Notifications.account_id == p.account_id)
                .where(Notifications.type == "auto_pay_requested")
                .where(Notifications.data["event_id"].astext == event.public_id)
                .where(Notifications.created_at >= since)
                .limit(1)
            )
        ).first()
        if not asked:
            notify(
                db,
                [p.account_id],
                "auto_pay_requested",
                {
                    "event_id": event.public_id,
                    "event_name": facts_of(event).name,
                    "team_name": team.name,
                    "from": captain.username if captain else "",
                    "amount_cents": event.entry_fee_cents,
                },
            )
    await db.commit()


async def set_players(
    user_id: str,
    public_id: str,
    player_ids: list[str],
    db: AsyncSession,
    entrant_id: str | None = None,
) -> HostedEventView:
    """
    The captain changes which of the team's players play, until the bracket is published. It's
    always a full roster. entrant_id picks which entry when they have several (solo events).
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    bracket = await _bracket(event.id, db)
    if bracket and bracket.status != "draft":
        raise HTTPException(
            status_code=409, detail="The event has started, so its roster is locked."
        )
    entry = await access.acting_entry(user_id, event, db, [entrant_id] if entrant_id else None)
    team = await db.get(Teams, entry.team_id) if entry.team_id else None
    if team is None or (await my_team_roles(user_id, db)).get(team.id) not in (
        "owner",
        "captain",
    ):
        raise HTTPException(
            status_code=403, detail="Only the team's owner or a captain can pick its players."
        )
    chosen = await _full_roster(team, player_ids, facts_of(event).team_size, db)
    await _check_players(event, chosen, db, entry)
    # Each Pays Own: whoever's newly picked pays now (checked before anything changes).
    charges = (
        await money.plan_charges(
            event, "each", user_id, await money.unpaid_players(entry, chosen, db), db
        )
        if entry.pay_mode == "each"
        else []
    )
    await db.execute(delete(BracketEntryPlayers).where(BracketEntryPlayers.entry_id == entry.id))
    db.add_all(
        [
            BracketEntryPlayers(
                id=uuid.uuid4(),
                event_id=event.id,
                entry_id=entry.id,
                team_id=team.id,
                profile_id=p.id,
            )
            for p in chosen
        ]
    )
    if facts_of(event).team_size == 1:
        entry.name = chosen[0].username
    try:
        await db.flush()
        # Refunds first: a player swapped out frees their "one paid payment per event" slot.
        await money.refund_unpicked(event, entry, db)
        await money.apply_charges(event, entry, charges, db)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="One of these players is already in this event."
        )
    await _refresh_and_notify(event, await entries_of(event.id, db), db)
    await db.commit()
    return await _event_out(event, user_id, db)


async def _remove_entry(event: BracketEvents, entry: BracketEntries, db: AsyncSession) -> None:
    await money.refund_entry(event, entry, db)
    await db.delete(entry)
    await db.flush()
    await _refresh_and_notify(event, await entries_of(event.id, db), db)
    await db.commit()


async def unregister(
    user_id: str, public_id: str, db: AsyncSession, entrant_id: str | None = None
) -> HostedEventView:
    """
    Takes an entry out: the team's owner or a captain, or in a solo event the player themself.
    entrant_id picks which entry when they have several.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    bracket = await _bracket(event.id, db)
    if bracket and bracket.status != "draft":
        raise HTTPException(
            status_code=409, detail="The bracket is live - you can't unregister now."
        )
    entries = await entries_of(event.id, db)
    if entrant_id:
        entries = [e for e in entries if str(e.id) == entrant_id]
    found = await access.viewer_entry(user_id, entries, db, solo=facts_of(event).team_size == 1)
    if not found:
        raise HTTPException(status_code=404, detail="You're not signed up.")
    if not found[1]:
        raise HTTPException(
            status_code=403, detail="Only the team's owner or a captain can unregister it."
        )
    await _remove_entry(event, found[0], db)
    return await _event_out(event, user_id, db)


async def remove_entrant(
    user_id: str, public_id: str, entrant_id: uuid.UUID, db: AsyncSession
) -> HostedEventView:
    event = await access.event_by_public_id(public_id, db, lock=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "remove_entrant")
    bracket = await _bracket(event.id, db)
    if bracket and bracket.status != "draft":
        raise HTTPException(
            status_code=409, detail="The bracket is live, so the entrant list is locked."
        )
    entry = await db.get(BracketEntries, entrant_id)
    if not entry or entry.event_id != event.id:
        raise HTTPException(status_code=404, detail="Entrant not found.")
    await _remove_entry(event, entry, db)
    return await _event_out(event, user_id, db)


# ---- teams (called from app.services.teams) ----------------------------------------


async def sync_team(team_id: uuid.UUID, db: AsyncSession) -> None:
    """
    After a team's members or name change: its entries in events that haven't started take the
    new name (team events; solo entries are named after their player), drop picked players who
    left the team, and move between signed up and needs players (keeping their spot).
    Events that have started keep their rosters as they were. The caller commits.
    """

    team = await db.get(Teams, team_id)
    if not team:
        return
    members = set(
        (await db.execute(select(TeamMembers.profile_id).where(TeamMembers.team_id == team_id)))
        .scalars()
        .all()
    )
    for entry in (
        (await db.execute(select(BracketEntries).where(BracketEntries.team_id == team_id)))
        .scalars()
        .all()
    ):
        bracket = await _bracket(entry.event_id, db)
        if bracket and bracket.status != "draft":
            continue
        event = await db.get_one(BracketEvents, entry.event_id)
        if facts_of(event).team_size > 1:
            entry.name = team.name
        gone = delete(BracketEntryPlayers).where(BracketEntryPlayers.entry_id == entry.id)
        if members:
            gone = gone.where(
                or_(
                    BracketEntryPlayers.profile_id.is_(None),
                    BracketEntryPlayers.profile_id.not_in(members),
                )
            )
        await db.execute(gone)
        await db.flush()
        await money.refund_unpicked(event, entry, db)
        await _refresh_and_notify(event, await entries_of(event.id, db), db)


async def before_team_deleted(team_id: uuid.UUID, db: AsyncSession) -> list[uuid.UUID]:
    """
    Drops the team's sign-ups for events that haven't started; events that have started keep the
    entry (the team is unlinked). Returns the event ids whose statuses need refreshing.
    """

    upcoming = []
    for entry in (
        (await db.execute(select(BracketEntries).where(BracketEntries.team_id == team_id)))
        .scalars()
        .all()
    ):
        bracket = await _bracket(entry.event_id, db)
        if not bracket or bracket.status == "draft":
            upcoming.append(entry.event_id)
            event = await db.get(BracketEvents, entry.event_id)
            # Only an event deleted mid-request is gone, and one that held money can't be deleted.
            if event is not None:
                await money.refund_entry(event, entry, db)
            await db.delete(entry)
    await db.flush()
    return upcoming


async def refresh_events(event_ids: Iterable[uuid.UUID], db: AsyncSession) -> None:
    for event_id in event_ids:
        event = await db.get(BracketEvents, event_id)
        if event:
            await _refresh_and_notify(event, await entries_of(event.id, db), db)


# ---- seeding and publishing ----------------------------------------------------------


async def save_draft(
    user_id: str, public_id: str, seeds: list[str], db: AsyncSession
) -> HostedEventView:
    """
    Saves (or replaces) the draft seeding. The response carries the bracket it makes, so the
    seeding page previews it straight from the server.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    actor = await permissions.actor_for(user_id, event, db)
    permissions.require(actor, "save_draft")
    bracket = await _bracket(event.id, db, lock=True)
    if bracket and bracket.status != "draft":
        raise HTTPException(
            status_code=409, detail="The bracket is already live. Reset it to reseed."
        )
    entries = await entries_of(event.id, db)
    allowed = {str(e.id) for e in entries if e.status == "signed_up"}
    if len(set(seeds)) != len(seeds) or not set(seeds) <= allowed:
        raise HTTPException(
            status_code=422,
            detail="Seeds must be signed-up entrants, each once. Entrants that still need players can't be seeded.",
        )
    fmt = await lookups.bracket_format(event.format, db)
    if len(seeds) < fmt.min_entrants:
        raise HTTPException(
            status_code=422,
            detail=f"You need at least {fmt.min_entrants} entrants to build a bracket.",
        )
    if bracket is None:
        bracket = Brackets(
            id=uuid.uuid4(),
            event_id=event.id,
            format=event.format,
            status="draft",
            created_by_profile_id=await permissions.acting_profile(actor, event, db),
        )
        db.add(bracket)
        await db.flush()
    await _write_seeds(bracket, seeds, db)
    await db.commit()
    return await _event_out(event, user_id, db)


async def _write_seeds(bracket: Brackets, seeds: list[str], db: AsyncSession) -> None:
    await db.execute(delete(BracketSeeds).where(BracketSeeds.bracket_id == bracket.id))
    db.add_all(
        [
            BracketSeeds(bracket_id=bracket.id, entry_id=uuid.UUID(s), seed=i + 1)
            for i, s in enumerate(seeds)
        ]
    )
    await db.flush()


async def publish(user_id: str, public_id: str, db: AsyncSession) -> HostedEventView:
    """
    Posts the bracket: rechecks the field (dropping entries that still need players), closes
    sign-ups, locks the event's rosters, creates the matches and tells everyone with a match. If the field changed since the draft was seeded, the
    draft is rebuilt with the current entrants and sent back for review instead (409).

    A listed LAN's bracket reconciles its entrants with paid pass orders first, drops nobody and
    opens no match chats (its entrants have no accounts); publishing alone freezes its entrants.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "publish")
    bracket = await _bracket(event.id, db, lock=True)
    if not bracket:
        raise HTTPException(status_code=409, detail="Save a seeding first.")
    if bracket.status != "draft":
        return await _event_out(event, user_id, db)

    await listed_brackets.reconcile_entrants(event, db)
    entries = await entries_of(event.id, db, lock=True)
    await _refresh_and_notify(event, entries, db)
    short = [e for e in entries if e.status != "signed_up"]
    if short:
        await _drop_short_entries(event, short, db)
        entries = [e for e in entries if e.status == "signed_up"]
    signed_up = [e for e in entries if e.status == "signed_up"]
    if event.min_entrants is not None and len(signed_up) < event.min_entrants:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Only {len(signed_up)} signed up, and this event needs at least {event.min_entrants} to start. It can start once more sign up."
            ),
        )
    cant_play = await access.accounts_that_cant_play(event, db)
    playing = await player_accounts(signed_up, db)
    for e in signed_up:
        if playing.get(e.id, set()) & cant_play:
            raise HTTPException(
                status_code=409,
                detail=f"{e.name} has a player who's running this event. Hosts and admins can't play in it.",
            )

    current = [str(e.id) for e in signed_up]
    seeds = await bsync.seeds_of(bracket, db)
    if set(seeds) != set(current):
        kept = [x for x in seeds if x in set(current)]
        await _write_seeds(bracket, kept + [x for x in current if x not in set(kept)], db)
        await db.commit()
        raise HTTPException(
            status_code=409,
            detail=(
                "The entrants changed since this bracket was seeded, so it's been rebuilt with the current field. "
                "Review the new bracket, then publish again."
            ),
        )

    _check_group_sizes(bracket, event, len(seeds))

    bracket.status, bracket.published_at = "published", clock.now()
    event.registration_open = False
    await db.flush()
    ready = await bsync.create_matches(event, bracket, db)
    if not access.is_listed_lan_bracket(event):
        await play.notify_ready(db, event, ready)
    await db.commit()
    return await _event_out(event, user_id, db)


def _check_group_sizes(bracket: Brackets, event: BracketEvents, entrant_count: int) -> None:
    """409 unless a group stage's entrants split evenly into groups of at least 3 (fewer would make
    it a worse double elimination). A draft may be uneven: the seeding page warns instead."""

    if not engine.has_group_stage(bracket.format):
        return
    if event.group_count is None:
        raise RuntimeError(f"Event {event.id} has a group stage format but no group count.")
    if entrant_count % event.group_count:
        raise HTTPException(
            status_code=409,
            detail=f"{entrant_count} entrants don't divide evenly into {event.group_count} groups. "
            "Add or remove entrants, then publish again.",
        )
    if entrant_count // event.group_count < 3:
        raise HTTPException(
            status_code=409,
            detail=f"Each group needs at least 3 entrants: {entrant_count} entrants only make "
            f"{entrant_count // event.group_count} per group in {event.group_count} groups.",
        )


async def _drop_short_entries(
    event: BracketEvents, short: list[BracketEntries], db: AsyncSession
) -> None:
    """
    At publishing, entries still short of players are taken out and told why. The caller commits.
    """

    accounts = await entry_accounts(short, db)
    for entry in short:
        notify(
            db,
            accounts.get(entry.id, ()),
            "entry_dropped",
            {
                "event_id": event.public_id,
                "event_name": facts_of(event).name,
                "team_name": entry.name,
            },
        )
        await money.refund_entry(event, entry, db)
        await db.delete(entry)
    await db.flush()


async def _throw_away_bracket(
    event: BracketEvents, bracket: Brackets | None, db: AsyncSession
) -> None:
    if bracket:
        await db.execute(delete(EventIssues).where(EventIssues.event_id == event.id))
        await db.delete(bracket)
        await db.flush()
    await _refresh_and_notify(event, await entries_of(event.id, db), db)
    await db.commit()


async def reset_bracket(user_id: str, public_id: str, db: AsyncSession) -> HostedEventView:
    """
    Throws the draft seeding away so the event can be reseeded. Once the bracket is published the
    host and admins can't reset it; only uSync staff can (admin_reset_bracket).
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "reset_draft")
    bracket = await _bracket(event.id, db, lock=True)
    if bracket and bracket.status != "draft":
        raise HTTPException(
            status_code=409,
            detail="The bracket is published, so it can't be reset. Contact uSync support if something's wrong with it.",
        )
    await _throw_away_bracket(event, bracket, db)
    return await _event_out(event, user_id, db)


async def admin_reset_bracket(user_id: str, public_id: str, db: AsyncSession) -> None:
    """
    uSync staff only (the route requires an admins row): throws a published bracket away, with its
    matches, reports and queue items, as long as no match has a result yet. Entries and rosters
    stay; sign-ups stay closed until the host reopens them.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    permissions.require(await permissions.actor_for(user_id, event, db), "reset_published_bracket")
    bracket = await _bracket(event.id, db, lock=True)
    if not bracket:
        raise HTTPException(status_code=409, detail="This event has no bracket.")
    played = (
        await db.execute(
            select(BracketMatches.id)
            .where(BracketMatches.bracket_id == bracket.id)
            .where(BracketMatches.status == "complete")
        )
    ).first() or (
        await db.execute(
            select(MatchReports.id)
            .join(BracketMatches, BracketMatches.id == MatchReports.match_id)
            .where(BracketMatches.bracket_id == bracket.id)
        )
    ).first()
    if played:
        raise HTTPException(
            status_code=409,
            detail="A match in this bracket already has a result, so it can't be reset.",
        )
    await _throw_away_bracket(event, bracket, db)


# ---- admins ----------------------------------------------------------------------------
#
# The owner invites player profiles to help run an event, as do uSync staff with money access for a
# listed LAN's bracket (event_permissions). The pending invite is the bell item (Accept /
# Decline). Once accepted they manage the event like the owner, except cancelling or deleting it or
# changing admins. Someone signed up to play can't be invited; they withdraw first.


async def _assert_not_playing(
    event: BracketEvents, account_id: uuid.UUID, message: str, db: AsyncSession
) -> None:
    entries = await entries_of(event.id, db)
    playing = await player_accounts(entries, db)
    registrants = set(
        (
            await db.execute(
                select(Profiles.account_id)
                .join(BracketEntries, BracketEntries.profile_id == Profiles.id)
                .where(BracketEntries.event_id == event.id)
            )
        )
        .scalars()
        .all()
    )
    if (
        any(str(account_id) in accounts for accounts in playing.values())
        or account_id in registrants
    ):
        raise HTTPException(status_code=409, detail=message)


async def _invite_admin(event: BracketEvents, profile_public_id: str, db: AsyncSession) -> str:
    """Invites the player profile to help run the event, and returns its username."""

    profile = (
        (await db.execute(select(Profiles).where(Profiles.public_id == profile_public_id)))
        .scalars()
        .first()
    )
    if not profile or profile.type != "player":
        raise HTTPException(status_code=404, detail="Player not found.")
    if permissions.owns_event(str(profile.account_id), event):
        raise HTTPException(status_code=409, detail="You already run this event.")
    existing = (
        (
            await db.execute(
                select(BracketEventAdmins)
                .where(BracketEventAdmins.event_id == event.id)
                .where(BracketEventAdmins.profile_id == profile.id)
            )
        )
        .scalars()
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"{profile.username} is already {'an admin' if existing.status == 'accepted' else 'invited'}.",
        )
    count = (
        await db.execute(select(func.count()).where(BracketEventAdmins.event_id == event.id))
    ).scalar_one()
    if count >= MAX_ADMINS:
        raise HTTPException(status_code=409, detail=f"An event can have up to {MAX_ADMINS} admins.")
    await _assert_not_playing(
        event,
        profile.account_id,
        f"{profile.username} is signed up to play in this event. They need to withdraw before you can invite them as an admin.",
        db,
    )
    db.add(
        BracketEventAdmins(
            id=uuid.uuid4(), event_id=event.id, profile_id=profile.id, status="pending"
        )
    )
    return profile.username


async def invite_admin(
    user_id: str, public_id: str, body: AdminInvite, db: AsyncSession
) -> HostedEventView:
    event = await access.event_by_public_id(public_id, db, lock=True)
    actor = await permissions.actor_for(user_id, event, db)
    permissions.require(actor, "invite_event_admin")
    player = await _invite_admin(event, body.profile, db)
    await _log_if_staff(actor, event, "event_admin_invite", db, player)
    await db.commit()
    return await _event_out(event, user_id, db)


async def remove_admin(
    user_id: str, public_id: str, admin_id: uuid.UUID, db: AsyncSession
) -> HostedEventView:
    """
    The owner (or uSync staff, as for inviting) removes an admin or cancels an invite, or an admin
    steps down.
    """

    event = await access.event_by_public_id(public_id, db, lock=True)
    admin = (
        (
            await db.execute(
                select(BracketEventAdmins)
                .where(BracketEventAdmins.id == admin_id)
                .where(BracketEventAdmins.event_id == event.id)
            )
        )
        .scalars()
        .first()
    )
    if not admin:
        raise HTTPException(status_code=404, detail="Admin not found.")
    # Stepping down from their own admin role or invite needs no permission.
    if admin.profile_id not in await access.my_profile_ids(user_id, db):
        actor = await permissions.actor_for(user_id, event, db)
        permissions.require(actor, "remove_event_admin")
        player = (await db.get_one(Profiles, admin.profile_id)).username
        await _log_if_staff(actor, event, "event_admin_remove", db, player)
    await db.delete(admin)
    await db.commit()
    return await _event_out(event, user_id, db)


def _no_host_ref(event_name: str) -> ProfileRefView:
    """Stands in as who sent an invite when the event has no host: the frontend needs a name."""

    return {"type": "host", "username": event_name, "public_id": "", "profile_picture": None}


async def my_admin_invites(user_id: str, db: AsyncSession) -> list[AdminInviteView]:
    rows = (
        (
            await db.execute(
                select(BracketEventAdmins, BracketEvents, Profiles, Games.name)
                .join(BracketEvents, BracketEvents.id == BracketEventAdmins.event_id)
                .join(BracketEvents.event)
                .options(contains_eager(BracketEvents.event))
                .outerjoin(Profiles, Profiles.id == Events.host_profile_id)
                .join(Games, Games.id == Events.game_id)
                .where(
                    BracketEventAdmins.profile_id.in_(
                        select(Profiles.id).where(Profiles.account_id == user_id)
                    )
                )
                .where(BracketEventAdmins.status == "pending")
                .order_by(BracketEventAdmins.created_at.desc())
            )
        )
        .tuples()
        .all()
    )
    invites: list[AdminInviteView] = []
    for invite, event, host, game in rows:
        facts = event_identity.facts_of(event)
        invites.append(
            {
                "id": str(invite.id),
                "eventId": event.public_id,
                "eventName": facts.name,
                "game": game,
                "startsAt": _iso(facts.starts_at),
                "host": _profile_ref(host) if host else _no_host_ref(facts.name),
            }
        )
    return invites


async def respond_admin_invite(
    user_id: str, invite_id: uuid.UUID, accept: bool, db: AsyncSession
) -> list[AdminInviteView]:
    invite = (
        (
            await db.execute(
                select(BracketEventAdmins)
                .where(BracketEventAdmins.id == invite_id)
                .where(
                    BracketEventAdmins.profile_id.in_(
                        select(Profiles.id).where(Profiles.account_id == user_id)
                    )
                )
                .where(BracketEventAdmins.status == "pending")
            )
        )
        .scalars()
        .first()
    )
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found.")
    if accept:
        [event] = await event_identity.lock_events(
            select(BracketEvents).where(BracketEvents.id == invite.event_id), db
        )
        me = await db.get_one(Profiles, invite.profile_id)
        await _assert_not_playing(
            event,
            me.account_id,
            "You're signed up to play in this event, so you can't be an admin of it. Withdraw first.",
            db,
        )
        invite.status = "accepted"
        notify(
            db,
            [event.event.user_id],
            "admin_joined",
            {
                "event_id": event.public_id,
                "event_name": facts_of(event).name,
                "player": me.username,
            },
        )
    else:
        await db.delete(invite)
    await db.commit()
    return await my_admin_invites(user_id, db)


# ---- playing (each returns the updated event) ---------------------------------------------


async def report(
    user_id: str, public_id: str, code: str, body: MatchScore, db: AsyncSession
) -> HostedEventView:
    return await _event_out(await play.report(user_id, public_id, code, body, db), user_id, db)


async def report_no_show(
    user_id: str, public_id: str, code: str, db: AsyncSession
) -> HostedEventView:
    return await _event_out(await play.report_no_show(user_id, public_id, code, db), user_id, db)


async def dispute(user_id: str, public_id: str, code: str, db: AsyncSession) -> HostedEventView:
    return await _event_out(
        await play.dispute_after_advancing(user_id, public_id, code, db), user_id, db
    )


async def rule(
    user_id: str, public_id: str, code: str, body: Ruling, db: AsyncSession
) -> HostedEventView:
    return await _event_out(await play.rule(user_id, public_id, code, body, db), user_id, db)


async def build_playoff(
    user_id: str, public_id: str, body: StaffPlayoffBuild, db: AsyncSession
) -> HostedEventView:
    """Staff build a listed LAN's Groups + Double Elimination playoff bracket (playoff_seeding)."""

    return await _event_out(
        await playoff_seeding.build_playoff(user_id, public_id, body, db), user_id, db
    )


async def reset_playoff(user_id: str, public_id: str, db: AsyncSession) -> HostedEventView:
    """Staff reset a listed LAN's Groups + Double Elimination playoff bracket (playoff_seeding)."""

    return await _event_out(
        await playoff_seeding.reset_playoff(user_id, public_id, db), user_id, db
    )


async def revert(
    user_id: str, public_id: str, decision_id: uuid.UUID, db: AsyncSession
) -> HostedEventView:
    return await _event_out(await play.revert(user_id, public_id, decision_id, db), user_id, db)


async def decisions(user_id: str, public_id: str, db: AsyncSession) -> list[DecisionView]:
    """
    The event's rulings, newest first, for the host's and admins' decision history.
    """

    event = await access.event_by_public_id(public_id, db)
    permissions.require(await permissions.actor_for(user_id, event, db), "see_decisions")
    bracket = await _bracket(event.id, db)
    if not bracket:
        return []
    rows = (
        (
            await db.execute(
                select(MatchDecisions, BracketMatches.code, Profiles.username)
                .join(BracketMatches, BracketMatches.id == MatchDecisions.match_id)
                .outerjoin(Profiles, Profiles.id == MatchDecisions.decided_by_profile_id)
                .where(BracketMatches.bracket_id == bracket.id)
                .order_by(MatchDecisions.created_at.desc())
            )
        )
        .tuples()
        .all()
    )
    reverted = {d.reverts_decision_id for d, _, _ in rows if d.reverts_decision_id}

    def result(
        status: RuledMatchStatus, a: int | None, b: int | None, winner: uuid.UUID | None
    ) -> DecisionResultView:
        return {
            "status": status,
            "scoreA": a,
            "scoreB": b,
            "winner": str(winner) if winner else None,
        }

    return [
        {
            "id": str(d.id),
            "matchId": code,
            "action": d.action,
            "by": who,
            "at": _iso(d.created_at),
            "before": result(d.prev_status, d.prev_score_a, d.prev_score_b, d.prev_winner_entry_id),
            "after": result(d.new_status, d.new_score_a, d.new_score_b, d.new_winner_entry_id),
            "reverted": d.id in reverted,
            "canRevert": d.action in ("award", "forfeit", "clear") and d.id not in reverted,
        }
        for d, code, who in rows
    ]
