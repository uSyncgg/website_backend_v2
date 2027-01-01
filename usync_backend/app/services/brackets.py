import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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
from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import (
    DomainError,
    FieldProblems,
    NotFound,
    required,
)
from app.models.admin import ActionDetails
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
from app.models.host_data import Events, EventType, LanEvents
from app.models.teams import TeamGames, TeamMembers, Teams
from app.models.users import Profiles, ProfileType
from app.models.wallet import LedgerAccounts
from app.schemas.brackets import (
    DEFAULT_ENTRY_FEE_TEXT,
    DEFAULT_PLATFORM,
    AdminInvite,
    EventCreate,
    EventDelay,
    EventUpdate,
    MatchScore,
    Registration,
    Ruling,
    SignupForm,
)
from app.schemas.event_drafts import HostedDraftFields
from app.schemas.event_images import OwnImagesOut
from app.schemas.staff_passes import StaffPlayoffBuild
from app.services import bracket_access as access
from app.services import bracket_engine as engine
from app.services import bracket_sync as bsync
from app.services import (
    event_cancelling,
    event_deleting,
    event_editing,
    event_identity,
    event_posting,
    lan_address,
    listed_brackets,
    lookups,
    match_chats,
    playoff_seeding,
    search_text,
    staff_changes,
)
from app.services import event_issues as issues
from app.services import event_lifecycle as lifecycle
from app.services import event_money as money
from app.services import event_permissions as permissions
from app.services import matches as play
from app.services.account_lock import lock_account_if_any
from app.services.admin_audit import old_and_new
from app.services.bracket_resets import ResetBy
from app.services.entries import (
    accounts_entered,
    entries_of,
    entry_accounts,
    entry_players,
    player_accounts,
)
from app.services.event_actions import Action
from app.services.event_identity import EventAndBracket, facts_of
from app.services.event_images import images_out, own_images, shown_images
from app.services.event_occasions import CONVERTING, OPENING_SIGN_UPS, POSTING, HostingOccasion
from app.services.event_page_paths import event_page_path
from app.services.lan_address import LanAddress
from app.services.naming import joined_names, moderate_name, new_public_id
from app.services.notifications import about_event, notify
from app.services.paging import StartAndId, read_page
from app.services.seo_text import seo_text

# Bracket hosting: events a host profile runs, their sign-ups and their brackets.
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
# - Bracket: a draft (seeds, previewed with the engine), then published
#   (match rows created; see bracket_sync and matches) and finally complete.
# - uSync staff can run any event as its admins do, except for the host's money (event_permissions).
#   Each change they make is audit logged and its owner told (staff_changes).
# - Only the host, admins and uSync staff see an unpublished bracket, the payment setup, sign-up
#   emails and answers; each entrant's own captain / player sees theirs.
# - Money (app.services.event_money): an entry fee is taken from the wallets as the entry is
#   created, in the same transaction, and refunded when the entry leaves before the bracket is
#   published (withdrawn, removed, dropped short of players, team deleted) or the event is
#   cancelled. Each Pays Own players swapped out are refunded and their replacements charged. A
#   guaranteed prize is taken from the host's wallet when sign-ups open. Money settings lock once
#   anyone signs up; an event that held money is cancelled, never deleted.
#
# Responses use the camelCase shape the frontend's bracket pages are built on (EventOut).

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


class EventImagesView(TypedDict):
    bannerImg: str
    headerImg: str
    headerImgIsDefault: bool


class HostedEventView(EventImagesView, event_identity.PlaceView):
    """
    A full hosted event, as its own page shows it to the viewer.
    """

    id: str
    name: str
    verified: bool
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
    timezone: str | None
    locationType: str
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
    canChangeHostsMoney: bool
    canDelete: bool
    isEventOwner: bool
    admins: list[EventAdminView]
    ownImages: OwnImagesOut | None
    openIssues: int
    viewerEntrantId: str | None
    viewerCanAct: bool
    viewerActsFor: list[str]
    bracket: EventBracketView | None
    listedLan: bool
    eventPagePath: str | None
    seoTitle: str
    seoDescription: str


class ViewerMatchView(TypedDict):
    id: str
    opponent: str


class EventSummaryView(EventImagesView):
    """
    A hosted event as the dashboard and profile cards show it.
    """

    id: str
    name: str
    verified: bool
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


class HostedEventCardView(EventImagesView, event_identity.PlaceView):
    """
    A hosted event as the public game pages list it.
    """

    id: str
    name: str
    verified: bool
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


def _images(event: Events) -> EventImagesView:
    shown = shown_images(event)
    return {
        "bannerImg": shown["banner_img"],
        "headerImg": shown["header_img"],
        "headerImgIsDefault": shown["header_img_is_default"],
    }


def _new_public_id() -> str:
    return new_public_id("evt-")


def _payments_out(
    payments: PaymentsData | None, can_manage: bool
) -> PaymentsData | PublicPaymentsView:
    """
    Those who can manage the event see the whole payment setup; everyone else only whether fees are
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
    account_id: str | None,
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
    member_of = await match_chats.member_chat_ids(event.id, account_id, db) if account_id else set()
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
        if can_manage or chat_ids.get(r.id) in member_of:
            view["chatId"] = str(chat_ids[r.id]) if r.id in chat_ids else None
        if can_manage or mine:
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
    players = await entry_players([entry.id for entry in entries], db)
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
    actor = await permissions.actor_for(user_id, event, db)
    is_event_owner = permissions.can(actor, "act_as_event_owner")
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
    bracket = await access.bracket_of(event.id, db)
    if (
        access.is_listed_lan_bracket(event)
        and not can_manage
        and not lifecycle.bracket_published(bracket)
    ):
        # Staff are still building a listed LAN's bracket: its teams show once it's published.
        entries = []
    viewer_entrants = await permissions.actor_entrants(actor, entries, db)
    pulling_out = permissions.pulling_out(event)
    viewer = viewer_entrants.viewer(pulling_out)
    match_viewer = viewer_entrants.viewer("report_result")
    # A captain can have several entrants in a solo event, and acts for each of them.
    acts_for = [str(entry.id) for entry in viewer_entrants.may_act_for(pulling_out)]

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
    if bracket and (can_manage or lifecycle.bracket_published(bracket)):
        seeds = await bsync.seeds_of(bracket, db)
        rows = await bsync.match_rows(bracket, db) if lifecycle.bracket_published(bracket) else []
        playoff = await bsync.playoff_seeds_of(bracket, db)
        bracket_out = {
            "status": bracket.status,
            "format": bracket.format,
            "seeds": seeds,
            "built": bsync.built_with_rows(bracket.format, seeds, rows, event.group_count, playoff),
            "matches": await _match_views(
                event, rows, match_viewer, actor.account_id, can_manage, db
            )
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
    place = (await event_identity.places_of([event], db))[event.id]
    seo = seo_text(event.event, game=game.name, location=place["venue"])
    return {
        "id": event.public_id,
        "name": facts.name,
        "verified": event.event.is_verified,
        **_images(event.event),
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
        "timezone": event.event.timezone,
        "locationType": event.location_type,
        **place,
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
        "stage": lifecycle.stage_of(event, bracket),
        "hostProfile": host.public_id if host else None,
        "host": _profile_ref(host) if host else None,
        "money": await money.event_money_out(event, db),
        "standings": [
            {"entrantId": str(entry_id), "placement": placement, "prizeCents": prize}
            for entry_id, placement, prize in await bsync.standings_of_event(event, bracket, db)
        ],
        "entrants": entrants,
        "canManage": can_manage,
        "canChangeHostsMoney": permissions.can(actor, "change_hosts_money"),
        "canDelete": await event_deleting.can_delete(actor, event, db),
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
        "ownImages": images_out(own_images(event.event)) if can_manage else None,
        "openIssues": (await issues.open_counts([event.id], db)).get(event.id, 0)
        if can_manage
        else 0,
        "viewerEntrantId": str(viewer[0].id) if viewer else None,
        "viewerCanAct": bool(viewer and viewer[1]),
        "viewerActsFor": acts_for,
        "bracket": bracket_out,
        "listedLan": access.is_listed_lan_bracket(event),
        "eventPagePath": event_page_path(event.event),
        "seoTitle": seo["seo_title"],
        "seoDescription": seo["seo_description"],
    }


async def get_event(public_id: str, user_id: str | None, db: AsyncSession) -> HostedEventView:
    event = await access.event_by_public_id(public_id, db)
    # Whoever runs a listed LAN's bracket loads its seeding page through here, so its entrants are
    # reconciled with paid pass orders first. Only for them: everyone else polls this read without
    # writing.
    actor = await permissions.actor_for(user_id, event, db)
    if permissions.can(actor, "reconcile_listed_bracket_entrants"):
        for locked in await event_identity.lock_events(
            select(BracketEvents).where(BracketEvents.id == event.id), db
        ):
            await listed_brackets.reconcile_entrants(locked, db)
        await db.commit()
    return await _event_out(event, user_id, db)


# ---- lists: summaries, a page at a time ------------------------------------------


def _cursor(event: BracketEvents) -> str:
    return StartAndId(event_identity.facts_of(event).starts_at, event.id).cursor()


def _after(cursor: str | None) -> ColumnElement[bool] | None:
    """
    Keyset paging on (starts_at, id), latest first.
    """

    if not cursor:
        return None
    last = StartAndId.from_cursor(cursor)
    return or_(
        Events.starts_at < last.starts_at,
        and_(Events.starts_at == last.starts_at, BracketEvents.id < last.id),
    )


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
    query = query.order_by(Events.starts_at.desc(), BracketEvents.id.desc())
    page = await read_page(query, limit, db)
    return {
        "events": await _summaries([event for (event,) in page.rows], user_id, db),
        "nextCursor": _cursor(page.last[0]) if page.last else None,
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
        is_event_owner = permissions.can(actor, "act_as_event_owner")
        can_manage = permissions.can(actor, "manage_event")
        entries = await entries_of(event.id, db) if user_id else []
        viewer = (await permissions.actor_entrants(actor, entries, db)).viewer(
            permissions.pulling_out(event)
        )
        viewer_match: ViewerMatchView | None = None
        winner, place, prize = None, None, None
        if lifecycle.bracket_published(bracket):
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
            if lifecycle.bracket_complete(bracket):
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
                "verified": event.event.is_verified,
                **_images(event.event),
                "eventType": event.event.event_type,
                "game": games.get(facts.game_id, ""),
                "gameTitle": titles.get(event.game_title_id, ""),
                "format": event.format,
                "formatLabel": format_labels.get(event.format, event.format),
                "teamSize": f"{facts.team_size}v{facts.team_size}",
                "startsAt": _iso(facts.starts_at),
                "stage": lifecycle.stage_of(event, bracket),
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
    user_id: str,
    db: AsyncSession,
    cursor: str | None = None,
    limit: int = PAGE_SIZE,
    *,
    own_listed: bool = True,
) -> EventSummaryListView:
    """
    Events the signed in account owns or is an admin of, latest start first.

    ::param own_listed include the brackets of listed LANs it owns, which own_listings has too
    """

    shown = permissions.managed_by_clause(user_id)
    if not own_listed:
        shown &= ~(permissions.owned_by_clause(user_id) & access.listed_lan_bracket_clause())
    return await _page(shown, user_id, db, cursor, limit)


async def entered_events(
    user_id: str, db: AsyncSession, cursor: str | None = None, limit: int = PAGE_SIZE
) -> EventSummaryListView:
    """
    Events the account is in: playing for an entrant, or owning / captaining a team entered.
    """

    condition = await permissions.entered_by_clause(user_id, db)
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
    last = StartAndId.from_cursor(cursor)
    # Its own condition, not `>` or `==` inside the or_, so the index scan can start from it.
    return and_(
        Events.starts_at >= last.starts_at,
        or_(Events.starts_at > last.starts_at, BracketEvents.id > last.id),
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
    that game and type but Past and Cancelled Events. One whose start is more than DISCOVER_GRACE
    past without a published bracket is left out.
    """

    game = await lookups.game_by_key(game_key, db)
    limit = max(1, min(limit, PAGE_SIZE))
    query = (
        _with_events(select(BracketEvents, Brackets.status))
        .outerjoin(Brackets, Brackets.event_id == BracketEvents.id)
        .where(
            Events.game_id == game.id,
            Events.event_type == event_type,
            # Not a listed LAN's bracket: the game page lists the listed LAN itself.
            lifecycle.hosted_in_listings_clause(),
            or_(
                lifecycle.bracket_published_clause(),
                Events.starts_at >= clock.now() - DISCOVER_GRACE,
            ),
        )
    )
    after = _after_soonest(cursor)
    if after is not None:
        query = query.where(after)
    page = await read_page(
        query.order_by(Events.starts_at.asc(), BracketEvents.id.asc()), limit, db
    )
    if not page.rows:
        return {"events": [], "nextCursor": None}

    events = [event for event, _ in page.rows]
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

    places = await event_identity.places_of(events, db)

    out: list[HostedEventCardView] = []
    for event, bracket_status in page.rows:
        facts = event_identity.facts_of(event)
        host_public_id, host_name = hosts.get(event.event.host_profile_id, (None, None))
        out.append(
            {
                "id": event.public_id,
                "name": facts.name,
                "verified": event.event.is_verified,
                **_images(event.event),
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
                **places[event.id],
                "entryFeeCents": event.entry_fee_cents,
                "prizeFunding": event.prize_funding,
                "guaranteeCents": event.guarantee_cents,
                "poolCents": pools.get(event.id, 0),
                "signedUp": signed_up.get(event.id, 0),
                "maxEntrants": event.max_entrants,
                "stage": lifecycle.stage_of_status(event, bracket_status),
            }
        )
    return {"events": out, "nextCursor": _cursor(page.last[0]) if page.last else None}


# ---- host: the event --------------------------------------------------------------


def _check_play_settings(
    *,
    final_best_of: int | None,
    min_entrants: int | None,
    max_entrants: int | None,
    format_min: int,
) -> None:
    problems = FieldProblems()
    if final_best_of is not None and final_best_of % 2 == 0:
        problems.add("finalBestOf", "Finals need an odd best of.")
    if min_entrants is not None and max_entrants is not None and min_entrants > max_entrants:
        problems.add("minEntrants", "The minimum can't be more than the maximum.")
    if max_entrants is not None and max_entrants < format_min:
        problems.add("maxEntrants", f"This format needs at least {format_min} entrants.")
    problems.raise_if_any()


def fitting_fields(form: Mapping[str, object]) -> dict[str, object]:
    """The form without the fields its type of hosted event doesn't have, whatever is in them."""

    unfitting = frozenset() if form.get("eventType") == "lan" else lan_address.FORM_KEYS
    return {field: value for field, value in form.items() if field not in unfitting}


@dataclass(frozen=True)
class _HostedSettings:
    """What running a hosted event needs, beyond the facts every event has."""

    format: BracketFormats
    picked: lookups.PickedGame
    team_size: int
    best_of: int
    money_columns: money.MoneyColumns
    admins: list[Profiles]


@dataclass(frozen=True)
class _HostedDetails:
    settings: _HostedSettings
    # Neither is set for an online event, and only one for a LAN.
    venue: str = ""
    address: LanAddress | None = None


HostedEventForm = EventCreate | HostedDraftFields


async def _check_hosted_details(
    owner_id: uuid.UUID, form: HostedEventForm, db: AsyncSession
) -> _HostedDetails:
    problems = FieldProblems()
    if form.event_type == "convention":
        problems.add("eventType", "uSync can't host a convention. List it instead.")
    with problems.gathering():
        settings = await _check_hosted_settings(owner_id, form, db)
    # POST /brackets still takes a missing entry fee as free, which the live site relies on (#345).
    if not isinstance(form, EventCreate) and not _sells_passes(form):
        with problems.gathering():
            event_posting.require_entry_fee(form.event_type, form.entry_fee_cents)
    venue = ""
    address: LanAddress | None = None
    if form.event_type == "lan":
        with problems.gathering():
            # POST /brackets takes the place as free text until #174 removes it.
            if isinstance(form, EventCreate):
                venue = required(form.venue.strip() or None, "venue", "Add where the LAN is held.")
            else:
                address = lan_address.address_to_publish(form)
    problems.raise_if_any()
    return _HostedDetails(settings, venue, address)


def _sells_passes(form: HostedEventForm) -> bool:
    return bool((form.payments or {}).get("enabled"))


async def _check_hosted_settings(
    owner_id: uuid.UUID, form: HostedEventForm, db: AsyncSession
) -> _HostedSettings:
    problems = FieldProblems()
    with problems.gathering():
        team_size = event_posting.players_per_side(form.team_size)
    format_min = 0
    with problems.gathering():
        bracket_format = await lookups.bracket_format(form.format, db, offered_to_hosts=True)
        format_min = bracket_format.min_entrants
    with problems.gathering():
        event_posting.check_tournament_game(form.event_type, form.game)
        picked = await lookups.resolve_game(
            form.game, form.game_title, form.game_mode, form.ruleset, db
        )
    with problems.gathering():
        best_of = event_posting.odd_best_of(form.best_of)
    with problems.gathering():
        _check_play_settings(
            final_best_of=form.final_best_of,
            min_entrants=form.min_entrants,
            max_entrants=form.max_entrants,
            format_min=format_min,
        )
    with problems.gathering():
        money_columns = money.money_settings(form, sells_passes=_sells_passes(form))
    with problems.gathering():
        admins = await _check_new_admins(owner_id, form.admins or [], db)
    problems.raise_if_any()
    return _HostedSettings(bracket_format, picked, team_size, best_of, money_columns, admins)


async def check_hosted_event(
    user_id: str, form: HostedEventForm, db: AsyncSession, *, problems: FieldProblems
) -> event_posting.CheckedEvent[HostedEventForm, _HostedDetails]:
    """event_posting.check_new_event for a hosted event."""

    return await event_posting.check_new_event(
        user_id,
        form,
        "post_hosted_event",
        lambda: _check_hosted_details(uuid.UUID(user_id), form, db),
        db,
        problems=problems,
    )


async def publish_hosted_event(
    checked: event_posting.CheckedEvent[HostedEventForm, _HostedDetails],
    db: AsyncSession,
    openai: AsyncOpenAI,
    *,
    event_id: uuid.UUID,
    registration_open: bool,
) -> BracketEvents:
    """
    Creates the hosted event a checked form describes, takes its guarantee if registration opens, and
    invites its admins. Refused if its name is, or if the wallet can't pay the guarantee. The caller
    commits.

    ::param checked from check_hosted_event, in the same transaction
    ::param event_id the new event's id
    """

    await event_posting.refuse_moderated_name(checked, openai)
    settings = checked.details.settings
    event = _new_bracket_event(checked.form, settings)
    lifecycle.start_sign_ups(event, registration_open)
    await event_identity.add_hosted_event(event, _new_event_facts(event_id, checked), db)
    await _start_hosting(event, settings, POSTING, db)
    return event


async def host_listed_event(
    user_id: str,
    event: Events,
    form: HostedDraftFields,
    db: AsyncSession,
    *,
    problems: FieldProblems,
) -> BracketEvents:
    """
    Checks a listed event's form like a hosted event's, and turns it into one with registration
    open. The event limit and name moderation don't run again: it already counts, and keeps its
    name. The caller has locked the event and checked that it can convert, and commits.

    ::param form the host's settings, with the event's own type and game
    ::param problems what's already wrong with the form, reported along with the rest
    """

    with problems.gathering():
        host = await event_posting.check_host(user_id, form, "post_hosted_event", CONVERTING, db)
    with problems.gathering():
        settings = await _check_hosted_settings(uuid.UUID(user_id), form, db)
    problems.raise_if_any()
    bracket = _new_bracket_event(form, settings)
    lifecycle.start_sign_ups(bracket, True)
    await event_identity.convert_to_hosted(
        bracket, event, db, host_profile_id=host.id, team_size=settings.team_size
    )
    await _start_hosting(bracket, settings, CONVERTING, db)
    return bracket


async def _start_hosting(
    event: BracketEvents,
    settings: _HostedSettings,
    occasion: HostingOccasion,
    db: AsyncSession,
) -> None:
    """Invites a new hosted event's admins, and takes its guarantee if registration is open."""

    for player in settings.admins:
        _add_admin_invite(event, player, db)
    if lifecycle.sign_ups_open(event):
        await money.fund_guarantee(event, occasion, db)


def _new_bracket_event(form: HostedEventForm, settings: _HostedSettings) -> BracketEvents:
    picked = settings.picked
    return BracketEvents(
        id=uuid.uuid4(),
        public_id=_new_public_id(),
        game_title_id=picked.title.id if picked.title else None,
        game_mode_id=picked.mode.id if picked.mode else None,
        ruleset_id=picked.ruleset.id if picked.ruleset else None,
        format=settings.format.key,
        best_of=settings.best_of,
        final_best_of=form.final_best_of if settings.format.has_final else None,
        max_entrants=form.max_entrants,
        min_entrants=form.min_entrants,
        platform=form.platform or DEFAULT_PLATFORM,
        restrictions=form.restrictions or [],
        location_type="in_person" if form.event_type == "lan" else "online",
        entry_fee=form.entry_fee or DEFAULT_ENTRY_FEE_TEXT,
        prize=(form.prize or "").strip(),
        no_show_minutes=form.no_show_minutes,
        payments=form.payments or PaymentsData(),
        signup_form=(form.signup_form or SignupForm()).model_dump(by_alias=True),
        delays=[],
        platform_fee_bps=money.platform_fee_bps(),
        **settings.money_columns,
    )


def _new_event_facts(
    event_id: uuid.UUID,
    checked: event_posting.CheckedEvent[HostedEventForm, _HostedDetails],
) -> event_identity.NewEventFacts:
    return event_identity.NewEventFacts(
        id=event_id,
        owner_id=checked.owner_id,
        host_profile_id=checked.host.id,
        event_type=_event_type.validate_python(checked.shared.event_type),
        name=checked.shared.name,
        game_id=checked.details.settings.picked.game.id,
        starts_at=checked.shared.starts_at,
        team_size=checked.details.settings.team_size,
        description=checked.form.description or "",
        venue=checked.details.venue,
        address=checked.details.address,
    )


async def create_event(
    user_id: str, body: EventCreate, db: AsyncSession, openai: AsyncOpenAI
) -> HostedEventView:
    # For the event limit. An account that hasn't finished signing up has no host profile, so the
    # check refuses it.
    await lock_account_if_any(uuid.UUID(user_id), db)
    event = await publish_hosted_event(
        await check_hosted_event(user_id, body, db, problems=FieldProblems()),
        db,
        openai,
        event_id=uuid.uuid4(),
        registration_open=body.registration_open,
    )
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
    openai: AsyncOpenAI,
) -> HostedEventView:
    values = body.model_dump(exclude_unset=True)
    values.pop("rules", None)
    if "name" in values:
        event_posting.event_name(values["name"])
        # Before taking the row lock: the moderation call is slow.
        await moderate_name(values["name"], openai, "event name")
    action: Action = (
        "edit_best_of" if LISTED_LAN_BRACKET_EDITS.issuperset(values) else "edit_details"
    )
    acting = await permissions.event_for_action(user_id, public_id, action, db, lock=True)
    event = acting.event
    if _changes_hosts_money(body, event):
        permissions.require(acting.actor, "change_hosts_money")
    before = await _edit_record(event, db)
    entries = await entries_of(event.id, db, lock=True)
    values = lifecycle.allowed_edits(acting.stage, values)
    bracket_format = await lookups.bracket_format(event.format, db)
    if "final_best_of" in values and not bracket_format.has_final:
        values["final_best_of"] = None
    problems = FieldProblems()
    if values.get("best_of") is not None:
        with problems.gathering():
            event_posting.odd_best_of(values["best_of"])
    with problems.gathering():
        _check_play_settings(
            final_best_of=values.get("final_best_of"),
            min_entrants=values.get("min_entrants", event.min_entrants),
            max_entrants=values.get("max_entrants", event.max_entrants),
            format_min=bracket_format.min_entrants,
        )
    problems.raise_if_any()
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
    if money.changes_settings(body, event):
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
    async with search_text.keeping_current(event.event, acting, db):
        await event_identity.change_facts(event, db, **shared)
    if "registration_open" in values:
        await lifecycle.set_sign_ups(event, values.pop("registration_open"), db)
    for key, value in values.items():
        setattr(event, key, value)
    await db.flush()
    if lifecycle.sign_ups_open(event):
        await money.fund_guarantee(event, OPENING_SIGN_UPS, db)
    changes = old_and_new(before, await _edit_record(event, db))
    if changes:
        await staff_changes.record_on_bracket(acting, "event_edit", db, changes)
    if "new_venue" in changes and event.event.event_type == "lan":
        lan = await db.get_one(LanEvents, event.event_id)
        await event_editing.tell_entrants_of_move(EventAndBracket(event.event, event), lan, db)
    await _refresh_and_notify(event, entries, db)
    await db.commit()
    return await _event_out(event, user_id, db)


def _changes_hosts_money(body: EventUpdate, event: BracketEvents) -> bool:
    """Whether the edit needs change_hosts_money. Sending what the event already has changes nothing."""

    sends_new_prize = "prize" in body.model_fields_set and (body.prize or "").strip() != event.prize
    return (
        sends_new_prize
        or money.changes_settings(body, event)
        # Closing them, or keeping them open, takes nothing.
        or (bool(body.registration_open) and not lifecycle.sign_ups_open(event))
    )


async def _edit_record(event: BracketEvents, db: AsyncSession) -> ActionDetails:
    """Everything update_event can change, as the audit log says it."""

    return {
        "name": facts_of(event).name,
        "description": event.event.description,
        "venue": (await event_identity.places_of([event], db))[event.id]["venue"],
        "ruleset_id": event.ruleset_id,
        "best_of": event.best_of,
        "final_best_of": event.final_best_of,
        "max_entrants": event.max_entrants,
        "min_entrants": event.min_entrants,
        "platform": event.platform,
        "restrictions": "; ".join(event.restrictions or []),
        "no_show_minutes": event.no_show_minutes,
        "registration_open": event.registration_open,
        "prize": event.prize,
        "entry_fee_cents": event.entry_fee_cents,
        "prize_funding": event.prize_funding,
        "guarantee_cents": event.guarantee_cents,
        "host_cut_bps": event.host_cut_bps,
        "payout_structure": ", ".join(map(str, event.payout_structure or [])),
    }


async def cancel_event(
    user_id: str, public_id: str, db: AsyncSession, after_commit: AfterCommit
) -> HostedEventView:
    """event_cancelling.cancel_as_owner, by a bracket's public id, for the event's page."""

    event = await access.event_by_public_id(public_id, db)
    await event_cancelling.cancel_as_owner(user_id, public_id, db, after_commit)
    return await _event_out(event, user_id, db)


async def delay_start(
    user_id: str, public_id: str, body: EventDelay, db: AsyncSession
) -> HostedEventView:
    """
    Moves the start time and tells everyone entered.
    """

    acting = await permissions.event_for_action(
        user_id, public_id, permissions.delaying, db, lock=True
    )
    event = acting.event
    old_start = facts_of(event).starts_at
    event.delays = [
        *(event.delays or []),
        {
            "from": _iso(old_start),
            "to": _iso(body.starts_at),
            "reason": body.reason.strip(),
            "at": _iso(clock.now()),
        },
    ]
    async with search_text.keeping_current(event.event, acting, db):
        await event_identity.change_facts(event, db, starts_at=body.starts_at)
    notify(
        db,
        await accounts_entered(event.id, db),
        "event_delayed",
        {
            "event_id": event.public_id,
            "event_name": facts_of(event).name,
            "starts_at": _iso(body.starts_at),
            "reason": body.reason.strip(),
        },
    )
    # Not record_on_bracket: the start of a listed LAN's bracket is the LAN's own.
    await staff_changes.record(
        acting.actor,
        acting.action,
        EventAndBracket(event.event, event),
        "event_delay",
        db,
        {
            **old_and_new({"starts_at": _iso(old_start)}, {"starts_at": _iso(body.starts_at)}),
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
    if await lifecycle.rosters_locked(event.id, db):
        return
    picked = await _picked_counts(event, db)
    changes = _refresh_statuses(entries, picked, facts_of(event).team_size)
    if not changes:
        return
    accounts = await entry_accounts([entry for entry, _ in changes], db)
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

    await permissions.require_for_accounts(
        event,
        [(profile.username, [str(profile.account_id)]) for profile in profiles],
        "be_picked_to_play",
        db,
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
    actor: permissions.Actor,
    team_public_id: str | None,
    event: BracketEvents,
    action: Action,
    db: AsyncSession,
) -> tuple[Teams, uuid.UUID]:
    """
    The team the signed in account is entering, and the profile they enter it as: they must own or
    captain it, and it must play the event's game.
    """

    if not team_public_id:
        raise HTTPException(status_code=422, detail="Pick a team to enter.")
    found = (
        (await db.execute(select(Teams).where(Teams.public_id == team_public_id))).scalars().first()
    )
    team, registrant = await permissions.require_team_entrant(actor, found, action, db)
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

    acting = await permissions.event_for_entrant_action(
        user_id, public_id, "register", db, lock=True
    )
    event, actor = acting.event, acting.actor
    permissions.require(actor, "sign_up_to_play")
    _check_signup(event, body)
    team, registrant = await _entering_team(actor, body.team_id, event, "register", db)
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

    acting = await permissions.event_for_entrant_action(user_id, public_id, "request_auto_pay", db)
    event = acting.event
    if not event.entry_fee_cents:
        raise HTTPException(status_code=409, detail="This event has no entry fee to pay.")
    team, registrant = await _entering_team(
        acting.actor, team_public_id, event, "request_auto_pay", db
    )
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

    acting = await permissions.event_for_entrant_action(
        user_id, public_id, "set_roster", db, lock=True
    )
    event = acting.event
    entries = await entries_of(event.id, db)
    if entrant_id:
        entries = [entry for entry in entries if str(entry.id) == entrant_id]
    entry, _ = await permissions.require_entrant(acting.actor, entries, "set_roster", db)
    team = await db.get_one(Teams, entry.team_id)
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

    acting = await permissions.event_for_entrant_action(
        user_id, public_id, permissions.pulling_out, db, lock=True
    )
    event = acting.event
    entries = await entries_of(event.id, db)
    if entrant_id:
        entries = [entry for entry in entries if str(entry.id) == entrant_id]
    entry, _ = await permissions.require_entrant(
        acting.actor, entries, permissions.pulling_out(event), db
    )
    await _remove_entry(event, entry, db)
    return await _event_out(event, user_id, db)


async def remove_entrant(
    user_id: str, public_id: str, entrant_id: uuid.UUID, db: AsyncSession
) -> HostedEventView:
    acting = await permissions.event_for_action(user_id, public_id, "remove_entrant", db, lock=True)
    event = acting.event
    entry = await db.get(BracketEntries, entrant_id)
    if not entry or entry.event_id != event.id:
        raise HTTPException(status_code=404, detail="Entrant not found.")
    await staff_changes.record_on_bracket(
        acting, "event_entrant_remove", db, {"entrant": entry.name}
    )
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
        if await lifecycle.rosters_locked(entry.event_id, db):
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


async def before_team_deleted(team: Teams, db: AsyncSession) -> list[uuid.UUID]:
    """
    Refuses (409) while the team is playing in a live bracket that isn't cancelled. Drops its
    sign-ups for events that haven't started; finished brackets keep the entry (the team is
    unlinked). Returns the event ids whose statuses need refreshing.
    """

    entries = (
        (await db.execute(select(BracketEntries).where(BracketEntries.team_id == team.id)))
        .scalars()
        .all()
    )
    # Every event before any bracket, as publish locks them, so neither can wait on the other;
    # held until the delete, so no bracket is published in between.
    events = {
        event.id: event
        for event in await event_identity.lock_events(
            select(BracketEvents).where(
                BracketEvents.id.in_({entry.event_id for entry in entries})
            ),
            db,
        )
    }
    brackets = {
        event_id: await access.bracket_of(event_id, db, lock=True) for event_id in sorted(events)
    }
    live = [
        facts_of(event).name
        for event in events.values()
        if lifecycle.is_live(event, brackets[event.id])
    ]
    if live:
        raise HTTPException(
            status_code=409,
            detail=f"{team.name} is playing in {joined_names(live)}. You can delete the team once "
            f"{'the event is' if len(live) == 1 else 'the events are'} finished.",
        )
    upcoming = []
    for entry in entries:
        if not lifecycle.bracket_published(brackets[entry.event_id]):
            upcoming.append(entry.event_id)
            await money.refund_entry(events[entry.event_id], entry, db)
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
    Saves (or replaces) the draft seeding, closing sign-ups. The response carries the bracket it
    makes, so the seeding page previews it straight from the server.
    """

    acting = await permissions.event_for_action(user_id, public_id, "save_draft", db, lock=True)
    event, bracket = acting.event, acting.bracket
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
    old_seeds = await bsync.seeds_of(bracket, db) if bracket else []
    bracket = await lifecycle.save_draft(
        event, bracket, await permissions.acting_profile(acting.actor, event, db), db
    )
    await _write_seeds(bracket, seeds, db)
    names = {str(entry.id): entry.name for entry in entries}
    await staff_changes.record_on_bracket(
        acting,
        "event_draft_save",
        db,
        old_and_new(
            {"seeds": _seeds_record(old_seeds, names)}, {"seeds": _seeds_record(seeds, names)}
        ),
    )
    await db.commit()
    return await _event_out(event, user_id, db)


def _seeds_record(seeds: list[str], names: Mapping[str, str]) -> str:
    # An entrant can have been removed since it was seeded.
    return "; ".join(names.get(seed, "a removed entrant") for seed in seeds)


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

    acting = await permissions.event_for_action(user_id, public_id, "publish", db, lock=True)
    event = acting.event
    bracket = lifecycle.bracket_for("publish", acting.bracket)
    if acting.no_op:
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
    playing = await player_accounts(signed_up, db)
    await permissions.require_for_accounts(
        event,
        [(entry.name, playing.get(entry.id, set())) for entry in signed_up],
        "be_published_playing",
        db,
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

    lifecycle.publish(event, bracket)
    await db.flush()
    ready = await bsync.create_matches(event, bracket, db)
    if not access.is_listed_lan_bracket(event):
        await play.notify_ready(db, event, ready)
    await staff_changes.record_on_bracket(acting, "event_publish", db)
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
    event: BracketEvents, bracket: Brackets | None, db: AsyncSession, *, by: ResetBy | None
) -> None:
    if bracket:
        await db.execute(delete(EventIssues).where(EventIssues.event_id == event.id))
        await lifecycle.throw_away_bracket(event, bracket, db, by=by)
    await _refresh_and_notify(event, await entries_of(event.id, db), db)
    await db.commit()


async def reset_bracket(user_id: str, public_id: str, db: AsyncSession) -> HostedEventView:
    """
    Throws the draft seeding away so the event can be reseeded. Once the bracket is published,
    only reset_published_bracket can.
    """

    acting = await permissions.event_for_action(user_id, public_id, "reset_draft", db, lock=True)
    if acting.bracket:
        await staff_changes.record_on_bracket(acting, "event_draft_reset", db)
    await _throw_away_bracket(acting.event, acting.bracket, db, by=None)
    return await _event_out(acting.event, user_id, db)


async def reset_published_bracket(
    account: LoginClaims, public_id: str, db: AsyncSession
) -> HostedEventView:
    """
    Throws a published bracket away, with its matches, reports and queue items, as long as no match
    has a result yet. Entries and rosters stay; sign-ups stay closed until the host reopens them.
    """

    acting = await permissions.event_for_action(
        account["sub"], public_id, "reset_published_bracket", db, lock=True
    )
    event = acting.event
    bracket = lifecycle.bracket_for("reset_published_bracket", acting.bracket)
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
            # Of a listed LAN, the bracket can go without the event.
            detail="A match in this bracket already has a result or a report, so it can't be reset. "
            "To start over, the LAN's owner or uSync can delete the bracket instead."
            if access.is_listed_lan_bracket(event)
            else "A match in this bracket already has a result, so it can't be reset.",
        )
    if not access.is_listed_lan_bracket(event):
        # The reset itself writes the audit log (bracket_resets).
        await staff_changes.tell_owner(
            EventAndBracket(event.event, event), "event_bracket_reset", account["sub"], db
        )
    as_staff = permissions.only_as_staff(acting.actor, acting.action)
    await _throw_away_bracket(event, bracket, db, by=ResetBy(account, as_staff))
    return await _event_out(event, account["sub"], db)


# ---- admins ----------------------------------------------------------------------------


async def _player_to_invite(profile_public_id: str, db: AsyncSession) -> Profiles:
    profile = await db.scalar(select(Profiles).where(Profiles.public_id == profile_public_id))
    if profile is None or profile.type != "player":
        raise NotFound("Player not found.")
    return profile


def _add_admin_invite(event: BracketEvents, player: Profiles, db: AsyncSession) -> None:
    db.add(
        BracketEventAdmins(
            id=uuid.uuid4(), event_id=event.id, profile_id=player.id, status="pending"
        )
    )


async def _check_new_admins(
    owner_id: uuid.UUID, picks: list[str], db: AsyncSession
) -> list[Profiles]:
    """
    The players picked to help run a new event, each once. Every one that can't is reported on a
    field of its own. The other reasons _invite_admin refuses need an event that already exists.
    """

    problems = FieldProblems()
    players: list[Profiles] = []
    for public_id in dict.fromkeys(picks):
        try:
            player = await _player_to_invite(public_id, db)
            permissions.require_on_new_event(
                owner_id, player.account_id, "be_invited_as_event_admin"
            )
        except DomainError as refused:
            problems.add(f"admins.{public_id}", refused.message)
        else:
            players.append(player)
    problems.raise_if_any()
    return players


async def _invite_admin(event: BracketEvents, profile_public_id: str, db: AsyncSession) -> str:
    """Invites the player profile to help run the event, and returns its username."""

    profile = await _player_to_invite(profile_public_id, db)
    invitee = [(profile.username, [str(profile.account_id)])]
    await permissions.require_for_accounts(event, invitee, "be_invited_as_event_admin", db)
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
    await permissions.require_for_accounts(event, invitee, "be_invited_while_signed_up", db)
    _add_admin_invite(event, profile, db)
    return profile.username


async def invite_admin(
    user_id: str, public_id: str, body: AdminInvite, db: AsyncSession
) -> HostedEventView:
    acting = await permissions.event_for_action(
        user_id, public_id, "invite_event_admin", db, lock=True
    )
    event = acting.event
    player = await _invite_admin(event, body.profile, db)
    await staff_changes.log(
        acting.actor,
        "invite_event_admin",
        EventAndBracket(event.event, event),
        "event_admin_invite",
        db,
        {"player": player},
    )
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
    admin, actor, action = await permissions.require_removing_admin(user_id, event, admin_id, db)
    await lifecycle.require(action, event, db, lock=True)
    if action == "remove_event_admin":
        player = (await db.get_one(Profiles, admin.profile_id)).username
        await staff_changes.log(
            actor,
            action,
            EventAndBracket(event.event, event),
            "event_admin_remove",
            db,
            {"player": player},
        )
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
    invite, event = await permissions.require_on_invite(
        user_id,
        invite_id,
        "accept_admin_invite" if accept else "decline_admin_invite",
        db,
        lock=accept,
    )
    if accept:
        me = await db.get_one(Profiles, invite.profile_id)
        invite.status = "accepted"
        notify(
            db,
            [event.event.user_id],
            "admin_joined",
            {
                **await about_event(EventAndBracket(event.event, event), db),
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
    """Builds a listed LAN's Groups + Double Elimination playoff bracket (playoff_seeding)."""

    return await _event_out(
        await playoff_seeding.build_playoff(user_id, public_id, body, db), user_id, db
    )


async def reset_playoff(user_id: str, public_id: str, db: AsyncSession) -> HostedEventView:
    """Resets a listed LAN's Groups + Double Elimination playoff bracket (playoff_seeding)."""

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

    bracket = (await permissions.event_for_action(user_id, public_id, "see_decisions", db)).bracket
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
