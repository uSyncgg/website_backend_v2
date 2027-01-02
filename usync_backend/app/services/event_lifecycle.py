import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, TypeGuard, get_args

from sqlalchemy import (
    ColumnElement,
    Date,
    DateTime,
    Select,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import Conflict, NotFound
from app.models.brackets import (
    BracketEvents,
    Brackets,
    BracketStatus,
    EventIssues,
)
from app.models.host_data import CancelReason, Events, EventType
from app.services import bracket_resets
from app.services.bracket_access import bracket_event_of, bracket_of, is_listed_lan_bracket
from app.services.bracket_resets import ResetBy
from app.services.entries import notify_sign_ups_closed
from app.services.event_actions import Action
from app.services.event_dates import (
    DEFAULT_TIMEZONE,
    event_timezone,
    is_after_last_day,
    local_day,
)
from app.services.event_identity import EventAndBracket
from app.services.stage_names import ListedStage, Stage

# When an event allows each named action (ADR backend-0008); who may do it is event_permissions'
# (ADR backend-0007). An event's Event Stage, listed or hosted, is worked out from its columns
# here and never stored, and every write that moves it between stages is here too. A listed LAN's
# own stage is a listed one, which decides what happens to the whole LAN; its bracket
# has a hosted one, for the other actions on the bracket itself. The two share one cancellation.
# The hosted stage table keeps the status codes and messages each action has always had, including
# where today's rules differ from spec #28's table (marked "Today:"): only the spec's listed
# behaviour changes may change a row.
#
# This module never imports money code: money modules move the money, then ask this one.

STAGES: tuple[Stage, ...] = get_args(Stage)

# The bracket statuses past the draft, which decide Live and Completed.
_STAGE_OF_BRACKET: dict[BracketStatus, Stage] = {"published": "live", "complete": "complete"}


def is_cancelled(event: Events | BracketEvents) -> bool:
    """::param event the event's own row, or its bracket's"""

    own = event.event if isinstance(event, BracketEvents) else event
    return own.cancelled_at is not None


def cancelled_clause() -> ColumnElement[bool]:
    """
    Whether an event, listed or hosted, is cancelled, for queries that join Events. Not by
    cancel_reason: LANs cancelled before hosts could cancel them have none.
    """

    return Events.cancelled_at.is_not(None)


async def event_cancelled(event_id: uuid.UUID, db: AsyncSession) -> bool:
    """Whether the event is cancelled as of now, whatever this session has already loaded."""

    found = await db.scalar(select(Events.id).where(Events.id == event_id, cancelled_clause()))
    return found is not None


def stage_of(event: BracketEvents, bracket: Brackets | None) -> Stage:
    return stage_of_status(event, bracket.status if bracket else None)


def stage_of_status(event: BracketEvents, bracket_status: BracketStatus | None) -> Stage:
    """stage_of, for a bracket status read alongside the event (None: no bracket)."""

    if is_cancelled(event):
        return "cancelled"
    if event.paid_out_at is not None:
        return "paid_out"
    if bracket_status is not None and bracket_status != "draft":
        return _STAGE_OF_BRACKET[bracket_status]
    return "registration" if event.registration_open else "seeding"


def listed_stage_of(event: Events) -> ListedStage:
    """
    A listed event's stage. It completes once its last day is over in its own timezone. With no last
    day, a league's is the day after it starts, and any other event completes at its start. A
    Seasonal League goes back to Upcoming instead. Without a start (some leagues), it's Upcoming.
    """

    return "cancelled" if is_cancelled(event) else _stage_by_dates(event, clock.now())


@dataclass(frozen=True)
class ListedDates:
    """
    When a listed event runs, whether it's stored or only what a form would make of it.

    ::param timezone None is Eastern
    """

    event_type: EventType
    starts_at: datetime | None
    end_date: date | None
    timezone: str | None

    def over(self, at: datetime | None = None) -> bool:
        """
        _dates_over_clause, for dates that aren't in a query.

        ::param at None for now
        """

        at = at or clock.now()
        if self.starts_at is None or self.starts_at > at:
            return False
        last_day = self._last_day(self.starts_at)
        return last_day is None or is_after_last_day(last_day, self._timezone, at)

    def _last_day(self, starts_at: datetime) -> date | None:
        """The last day the event is Underway. None if it never is."""

        if self.end_date is None and self.event_type == "league":
            return local_day(starts_at, self._timezone) + timedelta(days=1)
        return self.end_date

    @property
    def _timezone(self) -> str:
        return self.timezone or DEFAULT_TIMEZONE


def _dates_of(event: Events) -> ListedDates:
    return ListedDates(event.event_type, event.starts_at, event.end_date, event.timezone)


def between_seasons(event: Events) -> bool:
    """
    Whether a Seasonal League's dates are over, so it's Upcoming again and they shouldn't be shown:
    they're the last season's.
    """

    return event.is_seasonal and _dates_of(event).over()


@dataclass(frozen=True)
class ShownDates:
    """When an event runs, as players are shown it."""

    starts_at: datetime
    end_date: date | None
    timezone: str


def shown_dates(event: Events) -> ShownDates | None:
    """None if an event has no dates to show: it has no start, or is between seasons."""

    if event.starts_at is None or between_seasons(event):
        return None
    return ShownDates(event.starts_at, event.end_date, event_timezone(event))


def _stage_by_dates(event: Events, at: datetime) -> Literal["upcoming", "underway", "complete"]:
    """What a listed event's stage is at a time, leaving out whether it's cancelled."""

    if event.starts_at is None or event.starts_at > at:
        return "upcoming"
    if not _dates_of(event).over(at):
        return "underway"
    return "upcoming" if event.is_seasonal else "complete"


# ---- Past Events and listings ----------------------------------------------------------
# For queries on Events, listed and hosted. Not for listed platforms or league parents: they aren't
# events, so they have no stage.


def is_past_listed_event(event: Events) -> bool:
    """past_event_clause, for a listed event already loaded."""

    return listed_stage_of(event) == "complete"


def is_over(dates: ListedDates, *, is_seasonal: bool) -> bool:
    """is_past_listed_event, for an event that isn't posted yet."""

    return dates.over() and not is_seasonal


def past_event_clause() -> ColumnElement[bool]:
    """
    A Past Event: a listed or free hosted event that's Completed, or a prize event that's Paid-Out.
    A Cancelled Event isn't one.
    """

    hosted_finished = exists(
        select(BracketEvents.id)
        .where(BracketEvents.event_id == Events.id, _hosted_finished_clause())
        .correlate(Events)
    )
    return and_(
        ~cancelled_clause(),
        or_(
            and_(Events.hosting == "listed", _listed_complete_clause()),
            and_(Events.hosting == "hosted", hosted_finished),
        ),
    )


def unfinished_clause() -> ColumnElement[bool]:
    """
    An event still to come or running: neither a Past Event nor Cancelled. So a hosted prize event
    is unfinished until it's Paid-Out.
    """

    return and_(~cancelled_clause(), ~past_event_clause())


def not_over_clause() -> ColumnElement[bool]:
    """
    unfinished_clause, but without the hosted events that are Completed and wait to be Paid-Out.
    """

    completed = exists(
        select(BracketEvents.id)
        .where(BracketEvents.event_id == Events.id, bracket_complete_clause())
        .correlate(Events)
    )
    return and_(unfinished_clause(), ~and_(Events.hosting == "hosted", completed))


def in_listings_clause() -> ColumnElement[bool]:
    """What players are shown in listings."""

    return unfinished_clause()


def hosted_in_listings_clause() -> ColumnElement[bool]:
    """in_listings_clause, for hosted events only, not a listed LAN with a bracket."""

    return and_(
        Events.hosting == "hosted",
        # in_listings_clause already leaves cancelled events out, and every one of them has a
        # reason if it's hosted. But Postgres only uses ix_events_discover if the query says so.
        Events.cancel_reason.is_(None),
        in_listings_clause(),
    )


def shown_start_clause() -> ColumnElement[datetime | None]:
    """The start in shown_dates as a SQL value, null if there are none."""

    between_seasons = and_(_dates_over_clause(), Events.is_seasonal)
    return case((between_seasons, None), else_=Events.starts_at)


def _listed_complete_clause() -> ColumnElement[bool]:
    """listed_stage_of's Completed as a SQL condition, for an event that isn't cancelled."""

    return and_(_dates_over_clause(), ~Events.is_seasonal)


def _dates_over_clause() -> ColumnElement[bool]:
    """Whether a listed event has started and its last day is over, seasonal or not."""

    now = literal(clock.now(), DateTime(timezone=True))
    timezone = func.coalesce(Events.timezone, DEFAULT_TIMEZONE)
    day_after_start = cast(func.timezone(timezone, Events.starts_at), Date) + 1
    return and_(
        # Spelled out so the condition is false, not null, without a start: listings negate it.
        Events.starts_at.is_not(None),
        Events.starts_at <= now,
        or_(
            and_(Events.end_date.is_(None), Events.event_type != "league"),
            cast(func.timezone(timezone, now), Date)
            > func.coalesce(Events.end_date, day_after_start),
        ),
    )


def _hosted_finished_clause() -> ColumnElement[bool]:
    """
    Paid-Out, or Completed with no prizes to pay (an event with money owes them until it pays
    out). For a hosted event that isn't cancelled.
    """

    free_done = and_(BracketEvents.prize_funding.is_(None), bracket_complete_clause())
    return or_(BracketEvents.paid_out_at.is_not(None), free_done)


# ---- pass sales ------------------------------------------------------------------------


@dataclass(frozen=True)
class PassSales:
    """
    Whether an event's passes are on sale, by whether their tier needs a team. That stands in for
    competitor tiers until tiers have a type.

    ::param _closed why no pass is on sale, if none is
    ::param _started whether the event's start time has come
    """

    _closed: str | None
    _started: bool

    def on_sale(self, *, needs_team: bool) -> bool:
        return self._refusal(needs_team) is None

    def require_on_sale(self, *, needs_team: bool) -> None:
        """Raises why the tier isn't on sale (Conflict), unless it is."""

        refusal = self._refusal(needs_team)
        if refusal is not None:
            raise Conflict(refusal)

    def _refusal(self, needs_team: bool) -> str | None:
        if self._closed is None and needs_team and self._started:
            return "This event has started, so its team passes are no longer on sale."
        return self._closed


async def pass_sales(event_id: uuid.UUID, db: AsyncSession, *, lock: bool = False) -> PassSales:
    """
    What a listed or hosted event sells now: tiers that need a team until its start time, the
    others until it's Completed, and nothing once it's cancelled.

    ::param lock keep the event from being cancelled until the transaction ends. Take it before
        locking pass tiers or orders
    """

    event = await db.get(
        Events,
        event_id,
        # Shared, so buyers don't wait for each other. The lock an insert's foreign key check
        # takes isn't enough: it lets a cancel through.
        with_for_update={"read": True} if lock else None,
        populate_existing=lock,
    )
    if event is None:
        # Deleted since the caller found the pass, while this waited for its lock.
        raise NotFound("This event was deleted, so its passes are no longer on sale.")
    closed = None
    match await _any_stage_of(event, db):
        case "cancelled":
            closed = "This event was cancelled, so its passes are no longer on sale."
        case "complete" | "paid_out":
            closed = "This event is over, so its passes are no longer on sale."
    return PassSales(closed, _start_passed(event))


async def _any_stage_of(event: Events, db: AsyncSession) -> Stage | ListedStage:
    if event.hosting == "listed":
        return listed_stage_of(event)
    return await hosted_stage_of(await bracket_event_of(event, db), db)


async def hosted_stage_of(event: BracketEvents, db: AsyncSession) -> Stage:
    """stage_of, for a caller that hasn't loaded the event's bracket."""

    return stage_of(event, await bracket_of(event.id, db))


async def stages_of(
    targets: Sequence[EventAndBracket], db: AsyncSession
) -> dict[uuid.UUID, Stage | ListedStage]:
    """Each event's own stage, by its id: a listed LAN's, not its bracket's."""

    listed = {
        target.event.id: listed_stage_of(target.event)
        for target in targets
        if target.event.hosting == "listed"
    }
    brackets = [
        target.bracket
        for target in targets
        if target.bracket is not None and target.event.hosting == "hosted"
    ]
    statuses = dict(
        (
            await db.execute(
                select(Brackets.event_id, Brackets.status).where(
                    Brackets.event_id.in_([bracket.id for bracket in brackets])
                )
            )
        )
        .tuples()
        .all()
    )
    hosted = {
        bracket.event_id: stage_of_status(bracket, statuses.get(bracket.id)) for bracket in brackets
    }
    return listed | hosted


# ---- the stage table -------------------------------------------------------------------


@dataclass(frozen=True)
class StageRule[InStage: str]:
    """
    When an action is allowed: in every stage but those `refused` names, with their refusal (a 409).

    ::param refused the stages that refuse it, and the message each gives
    ::param no_op stages that allow it, but where it changes nothing
    """

    refused: Mapping[InStage, str]
    no_op: frozenset[InStage] = frozenset()


CANCELLED = "This event was cancelled."
PAID_OUT = "This event has paid out its prizes, so it can't be changed."
NOT_LIVE = "The bracket isn't live yet."
BRACKET_LIVE_NO_PULL_OUT = "The bracket is live - you can't unregister now."
CANCEL_BEFORE_DELETING = (
    "Cancel this event first, then delete it. An event that ever took money can't be deleted."
)
WENT_LIVE_CONTACT_USYNC = (
    "This event went live, so only uSync can delete it. Contact uSync support."
)
HOSTED_CANT_CLAIM = "uSync hosts this event now, so it can't be claimed."
PLAYOFF_NOT_READY = "Publish the bracket and play the group stage first."

BEFORE_LIVE: tuple[Stage, ...] = ("registration", "seeding")
LIVE_OR_COMPLETE: tuple[Stage, ...] = ("live", "complete")


def _every_stage() -> StageRule[Stage]:
    return StageRule({})


def _read_only(
    refused: Mapping[Stage, str] | None = None, no_op: tuple[Stage, ...] = ()
) -> StageRule[Stage]:
    """Refused once Paid-Out or Cancelled (their results and money stay as they are), and in `refused`."""

    return StageRule(
        {"paid_out": PAID_OUT, "cancelled": CANCELLED, **(refused or {})}, frozenset(no_op)
    )


def _until_live(message: str) -> StageRule[Stage]:
    return _read_only(dict.fromkeys(LIVE_OR_COMPLETE, message))


def _once_live(message: str = NOT_LIVE) -> StageRule[Stage]:
    return _read_only(dict.fromkeys(BEFORE_LIVE, message))


STAGE_RULES: dict[Action, StageRule[Stage]] = {
    # Views and actions before there's an event: every stage.
    "manage_event": _every_stage(),
    "act_as_event_owner": _every_stage(),
    "see_address": _every_stage(),
    "post_listed_event": _every_stage(),
    "post_hosted_event": _every_stage(),
    "manage_league_parent": _every_stage(),
    "post_unowned_event": _every_stage(),
    "give_division_to_parents_owner": _every_stage(),
    "search_addresses_as_staff": _every_stage(),
    "find_listed_events": _every_stage(),
    "see_event_claims": _every_stage(),
    "reconcile_listed_bracket_entrants": _every_stage(),
    "edit_best_of": _read_only(),
    # Live and Completed drop the frozen fields and refuse reopening: allowed_edits.
    "edit_details": _read_only(),
    # Checked inside editing its details, whose row decides when.
    "change_hosts_money": _every_stage(),
    # Only a listed event's (LISTED_STAGE_RULES).
    "edit_listed_details": _every_stage(),
    "edit_any_listed_details": _every_stage(),
    "move_listed_start": _every_stage(),
    "move_any_listed_start": _every_stage(),
    # Checked inside editing a listed event's details, whose row decides when.
    "set_past_listed_start": _every_stage(),
    "verify_listed_event": _every_stage(),
    "write_listed_search_text": _every_stage(),
    "move_league_between_parents": _every_stage(),
    "move_listed_lan_to_canada": _every_stage(),
    # Its start can also have passed before it's Live: require_on_whole.
    "move_hosted_start": _until_live(
        "The bracket is live, so only uSync can move this event to another timezone. Contact uSync "
        "support."
    ),
    "move_any_hosted_start": _read_only(),
    "see_listed_details": _every_stage(),
    # Once underway, a "start time moved" notice would mislead everyone entered. A listed LAN's own
    # stage decides instead (LISTED_STAGE_RULES), and staff delay it by delay_any_lan.
    "delay": _until_live("The bracket is live, so the start can't be delayed."),
    "delay_any_lan": _every_stage(),
    "remove_entrant": _until_live("The bracket is live, so the entrant list is locked."),
    "save_draft": _until_live("The bracket is already live. Reset it to reseed."),
    # Needs a draft: bracket_for. Today: allowed with sign-ups open, and a no-op once Live.
    "publish": _read_only(no_op=LIVE_OR_COMPLETE),
    "reset_draft": _until_live(
        "The bracket is published, so it can't be reset. Contact uSync support if something's "
        "wrong with it."
    ),
    "rule_on_match": _once_live(),
    "revert_ruling": _once_live(),
    # Today: these are allowed once Paid-Out or Cancelled too.
    "see_decisions": _every_stage(),
    "see_issue_queue": _every_stage(),
    "claim_issue": _every_stage(),
    "dismiss_issue": _every_stage(),
    "join_match_chat": _every_stage(),
    # Once cancelled, it also can't have been Live before that: require_on_whole.
    "delete_event": StageRule(
        {
            **dict.fromkeys(BEFORE_LIVE, CANCEL_BEFORE_DELETING),
            **dict.fromkeys(LIVE_OR_COMPLETE, WENT_LIVE_CONTACT_USYNC),
            "paid_out": PAID_OUT,
        }
    ),
    "delete_any_event": _every_stage(),
    "delete_listed_bracket": _read_only(),
    "invite_event_admin": _read_only(),
    "remove_event_admin": _read_only(),
    "step_down_as_event_admin": _read_only(),
    # Today: allowed once Paid-Out or Cancelled too.
    "accept_admin_invite": _every_stage(),
    "decline_admin_invite": _every_stage(),
    # Checked inside inviting an admin, whose row decides when.
    "be_invited_as_event_admin": _read_only(),
    "be_invited_while_signed_up": _read_only(),
    # Host and staff differ (ADR backend-0008): the host can't cancel once prizes are owed.
    "cancel_event": StageRule(
        {"complete": "The event is finished, so it can't be cancelled.", "paid_out": PAID_OUT},
        frozenset({"cancelled"}),
    ),
    "cancel_any_event": StageRule({"paid_out": PAID_OUT}, frozenset({"cancelled"})),
    # Only a listed event converts (LISTED_STAGE_RULES).
    "convert_event": StageRule(dict.fromkeys(STAGES, "This event is already hosted on uSync.")),
    # Only a listing can be claimed (LISTED_STAGE_RULES).
    "approve_event_claim": StageRule(dict.fromkeys(STAGES, HOSTED_CANT_CLAIM)),
    "reject_event_claim": _every_stage(),
    # Its entries and money need someone behind them.
    "undo_event_claim": StageRule(
        dict.fromkeys(STAGES, "uSync hosts this event now, so its owner can't be removed.")
    ),
    # Checked inside cancelling any event, whose row decides when.
    "cancel_event_that_held_money": _every_stage(),
    # Checked before every side action; the side's own action has the stage rule.
    "side_action": _every_stage(),
    # Reopening sign-ups keeps the draft, and publishing rechecks the field.
    "register": _read_only(
        {stage: "Sign-ups are closed." for stage in ("seeding", *LIVE_OR_COMPLETE)}
    ),
    # Today: allowed once Paid-Out.
    "request_auto_pay": StageRule({"cancelled": "This event has no entry fee to pay."}),
    "set_roster": _until_live("The event has started, so its roster is locked."),
    "pull_out": _until_live(BRACKET_LIVE_NO_PULL_OUT),
    "pull_out_of_solo_event": _until_live(BRACKET_LIVE_NO_PULL_OUT),
    "report_result": _once_live(),
    "report_no_show": _once_live(),
    "dispute_after_advancing": _once_live(),
    # Today: allowed once Paid-Out or Cancelled too.
    "call_admin": _every_stage(),
    # Checked inside registering, picking players and publishing, whose rows decide when.
    "sign_up_to_play": _every_stage(),
    "be_picked_to_play": _every_stage(),
    "be_published_playing": _every_stage(),
    # Before there's a bracket: the LAN's own stage decides (LISTED_STAGE_RULES).
    "create_listed_bracket": _every_stage(),
    # A listed LAN's bracket: its own progress decides, and its entrant edits check the draft there.
    "see_listed_bracket_entrants": _every_stage(),
    "add_listed_bracket_entrant": _read_only(),
    "change_listed_bracket_entrant": _read_only(),
    "remove_listed_bracket_entrant": _read_only(),
    # Needs a bracket: bracket_for. Today: a draft is thrown away too. Past that, a played match
    # refuses it.
    "reset_published_bracket": _read_only(),
    # Today: preview and check are allowed once Paid-Out or Cancelled.
    "preview_playoff": StageRule(dict.fromkeys(BEFORE_LIVE, PLAYOFF_NOT_READY)),
    "check_playoff": StageRule(dict.fromkeys(BEFORE_LIVE, PLAYOFF_NOT_READY)),
    "build_playoff": _once_live(PLAYOFF_NOT_READY),
    "reset_playoff": _once_live(PLAYOFF_NOT_READY),
}

# Actions on a whole event, listed or hosted, rather than on its bracket.
WholeEventAction = Literal[
    # A hosted event's, and a listed one's by its owner or by staff: event_permissions.editing_details
    # picks.
    "edit_details",
    "edit_listed_details",
    "edit_any_listed_details",
    "move_listed_start",
    "move_any_listed_start",
    "move_hosted_start",
    "move_any_hosted_start",
    "see_listed_details",
    "cancel_event",
    "cancel_any_event",
    "convert_event",
    "delete_event",
    "delete_any_event",
    "see_address",
    # Only on a listed LAN, while it has no bracket to act on.
    "create_listed_bracket",
    # Also on a listed platform or league parent, which has no stages.
    "approve_event_claim",
    "reject_event_claim",
    "undo_event_claim",
]

_OVER = "This event is over, so it can't be changed."
_STARTED_CANT_DELAY = "This event has started, so only uSync can delay it. Contact uSync support."

_STARTED_CONTACT_USYNC = (
    "This event has started, so only uSync can cancel it. Contact uSync support."
)
_STARTED_CANT_DELETE = "This event has started, so only uSync can delete it. Contact uSync support."

CANCELLED_CANT_CLAIM = "This event was cancelled, so it can't be claimed."

# When a listed event allows an action, by its own stage. A listed LAN's bracket has no say.
LISTED_STAGE_RULES: dict[Action, StageRule[ListedStage]] = {
    "edit_listed_details": StageRule({"complete": _OVER, "cancelled": CANCELLED}),
    # Past ones too, as their pages stay up.
    "edit_any_listed_details": StageRule({"cancelled": CANCELLED}),
    "move_listed_start": StageRule(
        {
            "underway": "This event has started, so only uSync can move its start. Contact uSync "
            "support.",
            "complete": _OVER,
            "cancelled": CANCELLED,
        }
    ),
    "move_any_listed_start": StageRule({"cancelled": CANCELLED}),
    "see_listed_details": StageRule({}),
    # Once it has started, a later start would make it Upcoming again, when its owner can cancel
    # and delete it and team passes are on sale.
    "delay": StageRule(
        {
            "underway": _STARTED_CANT_DELAY,
            "complete": _STARTED_CANT_DELAY,
            "cancelled": CANCELLED,
        }
    ),
    "delay_any_lan": StageRule({"cancelled": CANCELLED}),
    "cancel_event": StageRule(
        {"underway": _STARTED_CONTACT_USYNC, "complete": _STARTED_CONTACT_USYNC},
        frozenset({"cancelled"}),
    ),
    "cancel_any_event": StageRule({}, frozenset({"cancelled"})),
    "convert_event": StageRule(
        {
            "underway": "This event has started, so it can't be converted to hosted.",
            "complete": "This event is over, so it can't be converted to hosted.",
            "cancelled": "This event was cancelled, so it can't be converted to hosted. "
            "Post a new event instead.",
        }
    ),
    # Once cancelled, it also can't have started before that: require_on_whole.
    "delete_event": StageRule(
        {
            "upcoming": CANCEL_BEFORE_DELETING,
            "underway": _STARTED_CANT_DELETE,
            "complete": _STARTED_CANT_DELETE,
        }
    ),
    "delete_any_event": StageRule({}),
    "see_address": StageRule({}),
    "create_listed_bracket": StageRule(
        {"cancelled": "This LAN was cancelled, so it can't have a bracket."}
    ),
    # Past Events too, so a host's history on uSync is complete.
    "approve_event_claim": StageRule({"cancelled": CANCELLED_CANT_CLAIM}),
    "reject_event_claim": StageRule({}),
    "undo_event_claim": StageRule({}),
}

_WITHOUT_RULE = set(get_args(Action)) - set(STAGE_RULES)
if _WITHOUT_RULE:
    raise RuntimeError(f"Actions with no stage rule: {sorted(_WITHOUT_RULE)}")


@dataclass(frozen=True)
class Allowed:
    """
    The event's bracket and stage, once the stage allows the action.

    ::param bracket None before a seeding is saved
    ::param no_op the stage allows the action, but it changes nothing there
    """

    bracket: Brackets | None
    stage: Stage
    no_op: bool


def _apply[InStage: str](rule: StageRule[InStage], stage: InStage) -> bool:
    """
    Raises the stage's refusal (Conflict) unless it allows the action. True when the action changes
    nothing in this stage.
    """

    refusal = rule.refused.get(stage)
    if refusal is not None:
        raise Conflict(refusal)
    return stage in rule.no_op


def listed_stage_allows(action: Action, event: Events) -> bool:
    """Whether a listed event is in a stage that allows the action."""

    return listed_stage_of(event) not in LISTED_STAGE_RULES[action].refused


async def require_on_whole(
    action: WholeEventAction, target: EventAndBracket, db: AsyncSession, *, lock: bool
) -> bool:
    """
    _apply for a listed or hosted event. Its owner also can't delete one that was cancelled only
    after it had begun, whoever cancelled it. Those who run a hosted event can't move its
    start with its timezone once it has passed. A listed platform or league parent has no stages, so
    it's never refused.

    ::param lock row-lock the bracket, as the caller has the event
    """

    event = target.event
    if event.hosting is None:
        return False
    if event.hosting == "listed":
        no_op = _apply(LISTED_STAGE_RULES[action], listed_stage_of(event))
        if action == "delete_event" and _cancelled_after_start(event):
            raise Conflict(_STARTED_CANT_DELETE)
        return no_op
    if target.bracket is None:
        raise ValueError(f"Hosted event {event.id} has no bracket_events row")
    allowed = await require(action, target.bracket, db, lock=lock)
    if action == "delete_event" and await _went_live(target.bracket, allowed.bracket, db):
        raise Conflict(WENT_LIVE_CONTACT_USYNC)
    if action == "move_hosted_start" and _start_passed(event):
        raise Conflict(
            "This event's start has passed, so it can't move to another timezone. Delay it first."
        )
    return allowed.no_op


async def has_begun(target: EventAndBracket, db: AsyncSession) -> bool:
    """Whether its start has passed or, for a hosted event, its bracket went Live before that."""

    if _start_passed(target.event):
        return True
    if target.event.hosting == "listed" or target.bracket is None:
        return False
    return bracket_published(await bracket_of(target.bracket.id, db))


def _start_passed(event: Events) -> bool:
    return event.starts_at is not None and event.starts_at <= clock.now()


def _cancelled_after_start(event: Events) -> bool:
    return (
        event.cancelled_at is not None and _stage_by_dates(event, event.cancelled_at) != "upcoming"
    )


async def _went_live(event: BracketEvents, bracket: Brackets | None, db: AsyncSession) -> bool:
    """
    Whether the event was ever Live. A published bracket still says so once the event is cancelled,
    but one can be thrown away first (throw_away_bracket).
    """

    return bracket_published(bracket) or await bracket_resets.had_published_reset(event, db)


async def require(action: Action, event: BracketEvents, db: AsyncSession, *, lock: bool) -> Allowed:
    """
    Loads the event's bracket (row-locked when lock = True, as the event should be) and raises the
    stage's refusal unless it allows the action. On a listed LAN's bracket, the LAN's own stage
    decides the actions it has a rule for.
    """

    bracket = await bracket_of(event.id, db, lock=lock)
    stage = stage_of(event, bracket)
    if is_listed_lan_bracket(event) and action in LISTED_STAGE_RULES:
        no_op = _apply(LISTED_STAGE_RULES[action], listed_stage_of(event.event))
    else:
        no_op = _apply(STAGE_RULES[action], stage)
    return Allowed(bracket, stage, no_op)


# Actions that need the bracket itself, and what they say when there's none yet. Where the stage
# table already refuses every stage with no bracket, it's the same message.
BracketAction = Literal[
    "publish",
    "reset_published_bracket",
    "rule_on_match",
    "revert_ruling",
    "report_result",
    "report_no_show",
    "dispute_after_advancing",
    "preview_playoff",
    "check_playoff",
    "build_playoff",
    "reset_playoff",
]
_NO_BRACKET: dict[BracketAction, str] = {
    "publish": "Save a seeding first.",
    "reset_published_bracket": "This event has no bracket.",
    "rule_on_match": NOT_LIVE,
    "revert_ruling": NOT_LIVE,
    "report_result": NOT_LIVE,
    "report_no_show": NOT_LIVE,
    "dispute_after_advancing": NOT_LIVE,
    "preview_playoff": PLAYOFF_NOT_READY,
    "check_playoff": PLAYOFF_NOT_READY,
    "build_playoff": PLAYOFF_NOT_READY,
    "reset_playoff": PLAYOFF_NOT_READY,
}


def bracket_for(action: BracketAction, bracket: Brackets | None) -> Brackets:
    """The bracket the action needs, or its refusal (Conflict) when there's none yet."""

    if bracket is None:
        raise Conflict(_NO_BRACKET[action])
    return bracket


# ---- editing details -----------------------------------------------------------------

# So the rules entrants signed up under don't change once they're playing. Dropped silently.
FROZEN_ONCE_LIVE = frozenset(
    {"max_entrants", "min_entrants", "best_of", "final_best_of", "ruleset"}
)


def allowed_edits[Value](stage: Stage, changes: dict[str, Value]) -> dict[str, Value]:
    """
    The edits (by model field) the stage allows: once Live, the frozen fields are dropped and
    reopening sign-ups is refused (Conflict).
    """

    if stage not in LIVE_OR_COMPLETE:
        return changes
    if changes.get("registration_open"):
        raise Conflict("The bracket is live, so sign-ups can't reopen.")
    return {field: value for field, value in changes.items() if field not in FROZEN_ONCE_LIVE}


# ---- stage facts for code outside the actions ---------------------------------------------
# Team sync and deletion, profile deletion, event views and the sweeper ask these rather than
# reading the stage columns. The clauses are for queries on bracket_events.


def bracket_published(bracket: Brackets | None) -> TypeGuard[Brackets]:
    """
    Whether the bracket has been published: Live or Completed, and still so once the event is
    cancelled or paid out. From then on rosters are locked and its matches are public.
    """

    return bracket is not None and bracket.status != "draft"


def bracket_complete(bracket: Brackets | None) -> TypeGuard[Brackets]:
    """Whether every match of the bracket is decided (Completed, or since paid out or cancelled)."""

    return bracket is not None and bracket.status == "complete"


def is_live(event: BracketEvents, bracket: Brackets | None) -> bool:
    return stage_of(event, bracket) == "live"


async def rosters_locked(event_id: uuid.UUID, db: AsyncSession) -> bool:
    """Whether the event's bracket has been published (bracket_published), so its entries stay."""

    return bracket_published(await bracket_of(event_id, db))


def sign_ups_open(event: BracketEvents) -> bool:
    return event.registration_open


def _has_bracket(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    return exists(
        select(Brackets.id)
        .where(Brackets.event_id == BracketEvents.id, *conditions)
        .correlate(BracketEvents)
    )


def bracket_published_clause() -> ColumnElement[bool]:
    """bracket_published as a SQL condition."""

    return _has_bracket(Brackets.status != "draft")


def bracket_complete_clause() -> ColumnElement[bool]:
    """bracket_complete as a SQL condition."""

    return _has_bracket(Brackets.status == "complete")


def auto_cancel_due(limit: int) -> Select[tuple[BracketEvents]]:
    """
    Events with money and a minimum whose start time has come before their bracket was published,
    soonest first: the sweeper cancels those still short of their minimum.
    """

    return (
        select(BracketEvents)
        .join(BracketEvents.event)
        .where(BracketEvents.prize_funding.is_not(None))
        .where(~cancelled_clause())
        .where(BracketEvents.min_entrants.is_not(None))
        .where(Events.starts_at <= clock.now())
        .where(~bracket_published_clause())
        .order_by(Events.starts_at)
        .limit(limit)
    )


def payout_due(limit: int) -> Select[tuple[BracketEvents]]:
    """
    Completed events with money whose payout is due and whose admin queue has nothing open or
    claimed, longest due first: the sweeper pays them out.
    """

    open_issue = (
        select(EventIssues.id)
        .where(EventIssues.event_id == BracketEvents.id)
        .where(EventIssues.status.in_(("open", "claimed")))
    )
    return (
        select(BracketEvents)
        .join(BracketEvents.event)
        .where(BracketEvents.payout_due_at <= clock.now())
        .where(BracketEvents.paid_out_at.is_(None))
        .where(BracketEvents.prize_funding.is_not(None))
        .where(~cancelled_clause())
        .where(bracket_complete_clause())
        .where(~exists(open_issue))
        .order_by(BracketEvents.payout_due_at)
        .limit(limit)
    )


# ---- moving between stages -------------------------------------------------------------
# The only writes to the stage columns (bracket status, sign-ups open, payout due, paid out,
# cancelled). Each runs in the caller's transaction, on rows it has locked.

# How long final standings stand unchanged before an event with money pays out, so a result can
# still be corrected first.
PAYOUT_DELAY = timedelta(hours=24)


def start_sign_ups(event: BracketEvents, sign_ups_open: bool) -> None:
    """A new event's sign-ups, set before it's added: there's nobody to tell yet."""

    event.registration_open = sign_ups_open


async def set_sign_ups(event: BracketEvents, sign_ups_open: bool, db: AsyncSession) -> None:
    if sign_ups_open:
        event.registration_open = True
    else:
        await _close_sign_ups(event, db)


async def _close_sign_ups(event: BracketEvents, db: AsyncSession) -> None:
    """Registration Open to Seeding."""

    if not event.registration_open:
        return
    event.registration_open = False
    await notify_sign_ups_closed(event, db)


async def save_draft(
    event: BracketEvents,
    bracket: Brackets | None,
    created_by_profile_id: uuid.UUID | None,
    db: AsyncSession,
) -> Brackets:
    """
    Seeding: sign-ups close, so no one enters after the host has seeded. Returns the event's draft
    bracket, started when there's none yet (the caller writes its seeds).
    """

    await _close_sign_ups(event, db)
    if bracket is not None:
        return bracket
    bracket = Brackets(
        id=uuid.uuid4(),
        event_id=event.id,
        format=event.format,
        status="draft",
        created_by_profile_id=created_by_profile_id,
    )
    db.add(bracket)
    await db.flush()
    return bracket


def publish(event: BracketEvents, bracket: Brackets) -> None:
    # Publishing with sign-ups reopened skips Seeding, so no sign-ups-closed notice goes out: the
    # caller already tells short entries they're dropped.

    bracket.status, bracket.published_at = "published", clock.now()
    event.registration_open = False


async def throw_away_bracket(
    event: BracketEvents, bracket: Brackets, db: AsyncSession, *, by: ResetBy | None
) -> None:
    """
    Back to before seeding: the bracket goes, with its matches. Sign-ups stay as they are. A
    published bracket's reset is audit logged, as that's then all that says the event was Live.

    ::param by who may throw a published one away, or None if only a draft may go
    """

    if bracket_published(bracket):
        if by is None:
            raise ValueError(f"Event {event.public_id}'s published bracket can't go as a draft")
        bracket_resets.record_published_reset(by, event, db)
    await db.delete(bracket)
    await db.flush()


def settle_completion(bracket: Brackets, finished: bool) -> None:
    """
    Completed once every match is decided; back to Live when a correction reopens one.
    """

    if finished:
        if bracket.status != "complete":
            bracket.status, bracket.completed_at = "complete", clock.now()
    elif bracket.status == "complete":
        bracket.status, bracket.completed_at = "published", None


def restart_payout_clock(event: BracketEvents, decided: bool) -> None:
    """
    The final standings changed: an event with money pays out PAYOUT_DELAY from now, or not at all
    while they're undecided.
    """

    if event.prize_funding:
        event.payout_due_at = clock.now() + PAYOUT_DELAY if decided else None


def hold_payout(event: BracketEvents) -> None:
    """The payout couldn't go through: retried PAYOUT_DELAY from now."""

    event.payout_due_at = clock.now() + PAYOUT_DELAY


def mark_paid_out(event: BracketEvents) -> None:
    event.paid_out_at = clock.now()


def cancel(target: EventAndBracket, reason: CancelReason) -> None:
    """
    Cancelled, for good: sign-ups close and no payout is due. The money module has refunded
    everything first.
    """

    target.event.cancelled_at, target.event.cancel_reason = clock.now(), reason
    if target.bracket is not None:
        target.bracket.registration_open = False
        target.bracket.payout_due_at = None
