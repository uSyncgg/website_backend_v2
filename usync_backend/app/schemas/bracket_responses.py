from datetime import datetime

from pydantic import ConfigDict, Field

from app.models.brackets import (
    BracketStatus,
    EventDelayData,
    IssueData,
    NotificationData,
    NotificationType,
    PaymentsData,
    SignupFormData,
)
from app.schemas.event_images import OwnImagesOut
from app.schemas.responses import Out
from app.services.bracket_sync import BracketView
from app.services.brackets import (
    MatchView,
    PublicPaymentsView,
    RulesetView,
    StandingView,
    ViewerMatchView,
)
from app.services.event_money import EventMoney
from app.services.lookups import FormatMeta, GameMeta

# Response bodies for /brackets, in the camelCase shape the bracket pages use. These models list
# every field the API may send; anything not listed here never leaves the API.


class ProfileRef(Out):
    type: str | None = None
    username: str
    public_id: str
    profile_picture: str | None = None


class EntrantOut(Out):
    id: str
    name: str
    captain: str
    status: str
    registeredAt: str | None
    teamId: str | None
    teamName: str | None = None
    players: list[ProfileRef]
    roster: list[str]
    rosterSize: int
    # A listed LAN bracket's entrants have no uSync team or players: just a name and these.
    gamertags: list[str] = Field(default_factory=list)
    payMode: str | None = None
    paidPlayers: list[str] = Field(default_factory=list)
    # Only for the host, admins and the entrant's own captain / player.
    email: str | None = None
    answers: dict[str, str] | None = None
    pass_: str | None = Field(default=None, alias="pass", serialization_alias="pass")

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class AdminOut(Out):
    id: str
    status: str
    username: str
    public_id: str
    profile_picture: str | None = None


class PlayoffStateOut(Out):
    built: bool
    resettable: bool


class BracketOut(Out):
    status: BracketStatus
    format: str
    seeds: list[str]
    # Drawn by the frontend as it is.
    built: BracketView
    # Per playable match: the viewer's view of it (state, reports, timers, what they can do).
    matches: dict[str, MatchView]
    # Groups + Double Elimination only (null otherwise): whether the playoff bracket is built
    # (group results then lock) and whether staff can still reset it (no playoff result yet).
    playoff: PlayoffStateOut | None


class ShownImagesOut(Out):
    bannerImg: str
    headerImg: str
    headerImgIsDefault: bool


class PinOut(Out):
    """The event's pin on the map, as anyone may see it."""

    # Null for an event with no pin.
    lat: float | None
    long: float | None
    # Whether the pin is only near the venue.
    pinIsApproximate: bool


class EventOut(ShownImagesOut, PinOut):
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
    # The fewest entrants its format can build a bracket from (minEntrants is the event's own
    # sign-up minimum).
    formatMinEntrants: int
    teamSize: str
    bestOf: int
    finalBestOf: int | None
    # Groups + Double Elimination only (null otherwise): how many groups, their matches' best of.
    groupCount: int | None
    groupBestOf: int | None
    maxEntrants: int | None
    minEntrants: int | None
    platform: str
    restrictions: list[str]
    startsAt: str
    # A LAN's is the venue's. Null for a LAN without an address, and for a tournament that doesn't say.
    timezone: str | None
    locationType: str
    venue: str
    entryFee: str
    prize: str
    description: str
    # Old free text, kept for clients that still read it; new events leave it empty.
    rules: str
    # Null for games without rulesets.
    ruleset: RulesetView | None
    registrationOpen: bool
    noShowMinutes: int | None
    # The host's and Event Admins' view, or everyone else's.
    payments: PaymentsData | PublicPaymentsView
    signupForm: SignupFormData
    delays: list[EventDelayData]
    createdAt: str | None
    stage: str
    # Null once the host's profile is deleted (only finished or cancelled events outlive it).
    hostProfile: str | None
    host: ProfileRef | None
    money: EventMoney
    # Final placements once the bracket is complete, best first. Entrants can share a placement;
    # prizeCents is set once the event pays out.
    standings: list[StandingView] = Field(default_factory=list)
    entrants: list[EntrantOut]
    canManage: bool
    # Whether they may change the entry fee, prize and payout settings and open sign-ups. Of those who
    # can manage the event, only uSync staff without money access can't.
    canChangeHostsMoney: bool
    # Whether DELETE /brackets/{id} would work now for the signed in account.
    canDelete: bool
    isEventOwner: bool
    admins: list[AdminOut]
    # What there is to replace or remove. Null for anyone who can't manage the event, as its header can
    # be one that isn't shown.
    ownImages: OwnImagesOut | None
    openIssues: int
    viewerEntrantId: str | None
    viewerCanAct: bool
    viewerActsFor: list[str] = Field(default_factory=list)
    bracket: BracketOut | None
    # The bracket of a listed LAN's main event, run by the LAN's owner or uSync staff: no sign-ups, reports or chats.
    listedLan: bool = False
    # Its Event Page's path on the site, such as "/lans/friday-cup". Null for a hosted league, which
    # has none.
    eventPagePath: str | None
    seoTitle: str
    seoDescription: str


class EventSummary(ShownImagesOut):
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
    entryFeeCents: int | None = None
    prizeFunding: str | None = None
    guaranteeCents: int | None = None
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
    viewerPrizeCents: int | None = None


class EventPage(Out):
    events: list[EventSummary]
    nextCursor: str | None


class HostedEventCard(ShownImagesOut, PinOut):
    """
    A Hosted Event as the public game pages list it. Public on purpose: nothing host-only
    (open issues, admin flags, the viewer's entry) and nothing the event page wouldn't show.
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
    venue: str
    entryFeeCents: int | None
    prizeFunding: str | None
    guaranteeCents: int | None
    poolCents: int
    signedUp: int
    maxEntrants: int | None
    stage: str


class HostedEventPage(Out):
    events: list[HostedEventCard]
    nextCursor: str | None


class IssueOut(Out):
    id: str
    type: str
    label: str
    status: str
    matchId: str | None
    raisedBy: str | None
    data: IssueData
    createdAt: str | None
    claimedBy: str | None
    claimedAt: str | None
    closedBy: str | None
    closedAt: str | None


class QueueOut(Out):
    open: list[IssueOut]
    closed: list[IssueOut]


class ClaimOut(Out):
    matchId: str | None


class AdminInviteOut(Out):
    id: str
    eventId: str
    eventName: str
    game: str
    startsAt: str | None
    host: ProfileRef


class NotificationOut(Out):
    id: str
    type: NotificationType
    data: NotificationData
    read: bool
    created_at: datetime


class MetaOut(Out):
    games: list[GameMeta]
    formats: list[FormatMeta]
