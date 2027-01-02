import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    AfterCommit,
    LoginClaims,
    SitemapCache,
    get_after_commit,
    get_db,
    get_openai,
    get_readonly_db,
    get_sitemap_cache,
    optional_supabase_jwt,
    verify_supabase_jwt,
)
from app.core.limiter import MODERATE, limiter
from app.schemas.bracket_responses import (
    AdminInviteOut,
    ClaimOut,
    EventOut,
    EventPage,
    HostedEventPage,
    MetaOut,
    NotificationOut,
    QueueOut,
)
from app.schemas.brackets import (
    AdminInvite,
    AdminResponse,
    AutoPayRequest,
    EventCreate,
    EventDelay,
    EventUpdate,
    MatchScore,
    NotificationsRead,
    PlayersUpdate,
    Registration,
    Ruling,
    SeedsUpdate,
)
from app.schemas.chats import ChatOut
from app.schemas.lan_brackets import LanBracketFormatsOut
from app.schemas.lan_entrants import LanEntrantsOut
from app.schemas.staff_passes import (
    StaffPassEntrantAdd,
    StaffPassEntrantChange,
    StaffPlayoffBuild,
    StaffPlayoffCheckOut,
    StaffPlayoffPreviewOut,
)
from app.services import brackets as svc
from app.services import event_issues, listed_brackets, match_chats, playoff_seeding
from app.services.chats import ChatView
from app.services.event_deleting import delete_by_bracket
from app.services.lookups import BracketMeta, bracket_meta, format_options
from app.services.notifications import NotificationView, list_notifications, mark_read
from app.services.sitemap import invalidate_sitemap_cache

# Bracket hosting. Event routes return the event as the bracket pages use it (EventOut), with
# canManage / viewerEntrantId / viewerCanAct and the viewer's view of each match filled in for
# the signed in account. Host / admin routes also let uSync staff in, and 404 for anyone else.
# Lists are pages of summaries.
router = APIRouter(prefix="/brackets", tags=["Brackets"])
notifications_router = APIRouter(prefix="/notifications", tags=["Notifications"])


def _uid(claims: LoginClaims | None) -> str | None:
    return claims["sub"] if claims else None


# ---- reads -----------------------------------------------------------------


@router.get("/meta", response_model=MetaOut)
async def getMeta(db: AsyncSession = Depends(get_db)) -> BracketMeta:
    return await bracket_meta(db)


@router.get("/hosting", response_model=EventPage)
async def getHostingEvents(
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=50),
    own_listed: bool = Query(
        True,
        description="False leaves out the brackets of listed LANs the account owns, which GET "
        "/events/listed links to. Those it only helps run as an event admin stay.",
    ),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.EventSummaryListView:
    return await svc.hosting_events(claims["sub"], db, cursor, limit, own_listed=own_listed)


@router.get("/entered", response_model=EventPage)
async def getEnteredEvents(
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=50),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.EventSummaryListView:
    return await svc.entered_events(claims["sub"], db, cursor, limit)


@router.get("/admin-invites", response_model=list[AdminInviteOut])
async def getAdminInvites(
    claims: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_db)
) -> list[svc.AdminInviteView]:
    return await svc.my_admin_invites(claims["sub"], db)


@router.post("/admin-invites/{invite_id}", response_model=list[AdminInviteOut])
async def respondAdminInvite(
    invite_id: uuid.UUID,
    body: AdminResponse,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> list[svc.AdminInviteView]:
    return await svc.respond_admin_invite(claims["sub"], invite_id, body.accept, db)


@router.get("/profile/{public_id}", response_model=EventPage)
async def getProfileEvents(
    public_id: str,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=50),
    claims: LoginClaims | None = Depends(optional_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.EventSummaryListView:
    return await svc.profile_events(public_id, _uid(claims), db, cursor, limit)


@router.get("/discover", response_model=HostedEventPage)
async def getDiscoverEvents(
    game: str,
    type: Literal["league", "lan", "tournament"],
    cursor: str | None = None,
    limit: int = Query(6, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventCardListView:
    # Public: the Hosted Events a game's Leagues / LANs / Tournaments page lists. Declared
    # before /{event_id} so "discover" isn't read as an event id.
    return await svc.discover_events(game, type, db, cursor, limit)


@router.get("/lan-formats", response_model=LanBracketFormatsOut)
async def getLanBracketFormats(
    _: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_readonly_db)
) -> LanBracketFormatsOut:
    """The formats a listed LAN's owner can create its bracket with, in display order."""

    return LanBracketFormatsOut.model_validate(
        {"formats": await format_options(db, include_listed_only=True)}
    )


@router.get("/{event_id}", response_model=EventOut)
async def getEvent(
    event_id: str,
    claims: LoginClaims | None = Depends(optional_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.get_event(event_id, _uid(claims), db)


# ---- host: the event -------------------------------------------------------


@router.post("", response_model=EventOut)
@limiter.limit(MODERATE)
async def createEvent(
    request: Request,
    response: Response,
    body: EventCreate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
    sitemap_cache: SitemapCache = Depends(get_sitemap_cache),
) -> svc.HostedEventView:
    event = await svc.create_event(claims["sub"], body, db, openai)
    # Otherwise a new LAN stays out of the sitemap until its cache expires.
    await invalidate_sitemap_cache(sitemap_cache)
    return event


@router.patch("/{event_id}", response_model=EventOut)
async def updateEvent(
    event_id: str,
    body: EventUpdate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
) -> svc.HostedEventView:
    return await svc.update_event(claims["sub"], event_id, body, db, openai)


@router.delete("/{event_id}", status_code=204)
async def deleteEvent(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> None:
    """
    DELETE /events/{id} by a hosted event's public id. For a listed LAN's bracket, it deletes only
    the bracket, for the LAN's owner and staff allowed to manage money.
    """

    await delete_by_bracket(claims, event_id, db, after_commit)


@router.post("/{event_id}/cancel", response_model=EventOut)
@limiter.limit(MODERATE)
async def cancelEvent(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> svc.HostedEventView:
    """
    POST /events/{id}/cancel by a bracket's public id, returning the event. For a listed LAN's
    bracket, it cancels the whole LAN.
    """

    return await svc.cancel_event(claims["sub"], event_id, db, after_commit)


@router.post("/{event_id}/delays", response_model=EventOut)
@limiter.limit(MODERATE)
async def delayEvent(
    request: Request,
    response: Response,
    event_id: str,
    body: EventDelay,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> svc.HostedEventView:
    return await svc.delay_start(claims["sub"], event_id, body, db, after_commit)


@router.post("/{event_id}/admins", response_model=EventOut)
@limiter.limit(MODERATE)
async def inviteAdmin(
    request: Request,
    response: Response,
    event_id: str,
    body: AdminInvite,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.invite_admin(claims["sub"], event_id, body, db)


@router.delete("/{event_id}/admins/{admin_id}", response_model=EventOut)
async def removeAdmin(
    event_id: str,
    admin_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.remove_admin(claims["sub"], event_id, admin_id, db)


@router.delete("/{event_id}/entrants/{entrant_id}", response_model=EventOut)
async def removeEntrant(
    event_id: str,
    entrant_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.remove_entrant(claims["sub"], event_id, entrant_id, db)


# ---- sign-ups --------------------------------------------------------------


@router.post("/{event_id}/registration", response_model=EventOut)
@limiter.limit(MODERATE)
async def register(
    request: Request,
    response: Response,
    event_id: str,
    body: Registration,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.register(claims["sub"], event_id, body, db)


@router.post("/{event_id}/auto-pay-requests", status_code=204)
@limiter.limit(MODERATE)
async def requestAutoPay(
    request: Request,
    response: Response,
    event_id: str,
    body: AutoPayRequest,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> None:
    await svc.request_auto_pay(claims["sub"], event_id, body.team_id, body.players, db)


@router.put("/{event_id}/registration/players", response_model=EventOut)
@limiter.limit(MODERATE)
async def setPlayers(
    request: Request,
    response: Response,
    event_id: str,
    body: PlayersUpdate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.set_players(claims["sub"], event_id, body.players, db, body.entrant_id)


@router.delete("/{event_id}/registration", response_model=EventOut)
async def unregister(
    event_id: str,
    entrant_id: str | None = Query(default=None, alias="entrantId"),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.unregister(claims["sub"], event_id, db, entrant_id)


# ---- bracket ---------------------------------------------------------------


@router.put("/{event_id}/bracket", response_model=EventOut)
async def saveDraft(
    event_id: str,
    body: SeedsUpdate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.save_draft(claims["sub"], event_id, body.seeds, db)


@router.post("/{event_id}/bracket/publish", response_model=EventOut)
async def publishBracket(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.publish(claims["sub"], event_id, db)


@router.delete("/{event_id}/bracket", response_model=EventOut)
async def resetBracket(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.reset_bracket(claims["sub"], event_id, db)


@router.delete("/{event_id}/bracket/published", response_model=EventOut)
@limiter.limit(MODERATE)
async def resetPublishedBracket(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    """
    Throws a published bracket away so it can be reseeded, until any match has a result or a report
    (409). For whoever runs a listed LAN, and uSync staff; a hosted event's is staff's only. Apart from
    DELETE /brackets/{event_id}/bracket, so a page that still shows a draft can't reset a live one.
    """

    return await svc.reset_published_bracket(claims, event_id, db)


# ---- a listed LAN's bracket: its owner, event admins and uSync staff ---------------------------
# 404 for a hosted event, whoever asks.


@router.get("/{event_id}/lan-entrants", response_model=LanEntrantsOut)
async def getLanEntrants(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> LanEntrantsOut:
    """
    The entrants of a listed LAN's bracket, with nothing about who bought their passes. While it's a
    draft, they're first reconciled with the LAN's paid team passes.
    """

    return (await listed_brackets.list_entrants(claims["sub"], event_id, db)).for_hosts()


@router.post("/{event_id}/lan-entrants", response_model=LanEntrantsOut, status_code=201)
@limiter.limit(MODERATE)
async def addLanEntrant(
    request: Request,
    response: Response,
    event_id: str,
    body: StaffPassEntrantAdd,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> LanEntrantsOut:
    """
    Adds a team by hand. Returns the entrant list. 409 if the name is taken (ignoring case) or the
    bracket is published.
    """

    return (await listed_brackets.add_entrant(claims["sub"], event_id, body, db)).for_hosts()


@router.patch("/{event_id}/lan-entrants/{entrant_id}", response_model=LanEntrantsOut)
@limiter.limit(MODERATE)
async def changeLanEntrant(
    request: Request,
    response: Response,
    event_id: str,
    entrant_id: uuid.UUID,
    body: StaffPassEntrantChange,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> LanEntrantsOut:
    """
    Edits an entrant's name or gamertags, or leaves one with a pass out of the bracket or puts it
    back, while the bracket is a draft. Returns the entrant list.
    """

    changed = await listed_brackets.change_entrant(claims["sub"], event_id, entrant_id, body, db)
    return changed.for_hosts()


@router.delete("/{event_id}/lan-entrants/{entrant_id}", response_model=LanEntrantsOut)
@limiter.limit(MODERATE)
async def removeLanEntrant(
    request: Request,
    response: Response,
    event_id: str,
    entrant_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> LanEntrantsOut:
    """
    Removes a team added by hand while the bracket is a draft; one with a pass is left out instead.
    Returns the entrant list.
    """

    removed = await listed_brackets.remove_entrant(claims["sub"], event_id, entrant_id, db)
    return removed.for_hosts()


@router.get("/{event_id}/bracket/playoff", response_model=StaffPlayoffPreviewOut)
async def getPlayoffPreview(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> StaffPlayoffPreviewOut:
    """
    The proposed playoff seeding of a Groups + Double Elimination bracket, from its final group
    standings, with every tie the rules can't break. 409 if it has no group stage, isn't published
    or a group match has no result.
    """

    return await playoff_seeding.playoff_preview(claims["sub"], event_id, db)


@router.post("/{event_id}/bracket/playoff/check", response_model=StaffPlayoffCheckOut)
@limiter.limit(MODERATE)
async def checkPlayoff(
    request: Request,
    response: Response,
    event_id: str,
    body: StaffPlayoffBuild,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> StaffPlayoffCheckOut:
    """
    The winners round 1 group rematches a playoff seeding leads to, without building it. Same
    refusals as building.
    """

    return await playoff_seeding.check_playoff(claims["sub"], event_id, body, db)


@router.post("/{event_id}/bracket/playoff", response_model=EventOut)
@limiter.limit(MODERATE)
async def buildPlayoff(
    request: Request,
    response: Response,
    event_id: str,
    body: StaffPlayoffBuild,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    """
    Builds the playoff bracket from the preview's seeding, with tied entrants in the order they were
    settled. 409 if it's already built, 422 if anything but tied entrants moved.
    """

    return await svc.build_playoff(claims["sub"], event_id, body, db)


@router.delete("/{event_id}/bracket/playoff", response_model=EventOut)
@limiter.limit(MODERATE)
async def resetPlayoff(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    """
    Deletes the playoff seeding and matches, so group results can change and it can be built again.
    409 if it isn't built or a playoff match has a result.
    """

    return await svc.reset_playoff(claims["sub"], event_id, db)


@router.post("/{event_id}/matches/{match_id}/reports", response_model=EventOut)
@limiter.limit(MODERATE)
async def reportScore(
    request: Request,
    response: Response,
    event_id: str,
    match_id: str,
    body: MatchScore,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.report(claims["sub"], event_id, match_id, body, db)


@router.post("/{event_id}/matches/{match_id}/no-show", response_model=EventOut)
@limiter.limit(MODERATE)
async def reportNoShow(
    request: Request,
    response: Response,
    event_id: str,
    match_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.report_no_show(claims["sub"], event_id, match_id, db)


@router.post("/{event_id}/matches/{match_id}/dispute", response_model=EventOut)
@limiter.limit(MODERATE)
async def disputeResult(
    request: Request,
    response: Response,
    event_id: str,
    match_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.dispute(claims["sub"], event_id, match_id, db)


@router.post("/{event_id}/matches/{match_id}/ruling", response_model=EventOut)
async def ruleOnMatch(
    event_id: str,
    match_id: str,
    body: Ruling,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.rule(claims["sub"], event_id, match_id, body, db)


@router.get("/{event_id}/decisions", response_model=list[svc.DecisionView])
async def getDecisions(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> list[svc.DecisionView]:
    return await svc.decisions(claims["sub"], event_id, db)


@router.post("/{event_id}/decisions/{decision_id}/revert", response_model=EventOut)
async def revertDecision(
    event_id: str,
    decision_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.HostedEventView:
    return await svc.revert(claims["sub"], event_id, decision_id, db)


# ---- match chats ---------------------------------------------------------------


@router.post("/{event_id}/matches/{match_id}/chat/join", response_model=ChatOut)
async def joinMatchChat(
    event_id: str,
    match_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> ChatView:
    return await match_chats.join(claims["sub"], event_id, match_id, db)


@router.post("/{event_id}/matches/{match_id}/call-admin", response_model=ChatOut)
@limiter.limit(MODERATE)
async def callAdmin(
    request: Request,
    response: Response,
    event_id: str,
    match_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> ChatView:
    return await match_chats.call_admin(claims["sub"], event_id, match_id, db)


# ---- the admin queue ---------------------------------------------------------


@router.get("/{event_id}/issues", response_model=QueueOut)
async def getQueue(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_issues.QueueView:
    return await event_issues.queue(claims["sub"], event_id, db)


@router.post("/{event_id}/issues/{issue_id}/claim", response_model=ClaimOut)
async def claimIssue(
    event_id: str,
    issue_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_issues.IssueClaimView:
    return await event_issues.claim(claims["sub"], event_id, issue_id, db)


@router.post("/{event_id}/issues/{issue_id}/dismiss", response_model=QueueOut)
async def dismissIssue(
    event_id: str,
    issue_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_issues.QueueView:
    return await event_issues.dismiss(claims["sub"], event_id, issue_id, db)


# ---- notifications ---------------------------------------------------------


@notifications_router.get("", response_model=list[NotificationOut])
async def getNotifications(
    claims: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_db)
) -> list[NotificationView]:
    return await list_notifications(claims["sub"], db)


@notifications_router.post("/read", response_model=list[NotificationOut])
async def readNotifications(
    body: NotificationsRead,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> list[NotificationView]:
    return await mark_read(claims["sub"], body.ids, db)
