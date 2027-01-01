import uuid
from datetime import datetime
from typing import Literal, NotRequired, TypedDict

from pydantic import StrictBool, with_config
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.host_data import Events

# What the JSON columns hold.


class SignupQuestionData(TypedDict):
    label: str
    type: str
    options: str
    required: bool


class SignupFormData(TypedDict, total=False):
    playerFields: list[str]
    questions: list[SignupQuestionData]


# Set on both, or they'd refuse unknown keys only in the forms that do, and need a schema for each.
@with_config(extra="ignore")
class PassTierData(TypedDict, total=False):
    name: str
    # Typed in by the host, so text.
    price: str
    capacity: str


@with_config(extra="ignore")
class PaymentsData(TypedDict, total=False):
    """
    The passes a host sells for an event.
    """

    # Strict, or Pydantic would turn 1 and "yes" into true.
    enabled: StrictBool
    notifyEmail: str
    tiers: list[PassTierData]


# Built by call because "from" is a Python keyword.
EventDelayData = TypedDict("EventDelayData", {"from": str, "to": str, "reason": str, "at": str})


class ReportedScore(TypedDict):
    scoreA: int
    scoreB: int


class IssueData(TypedDict):
    summary: NotRequired[str]
    # By entry id, for a disputed score.
    reports: NotRequired[dict[str, ReportedScore]]
    # The entry id reported as a no-show.
    against: NotRequired[str]


# Every notification type, with the `data` keys each one sets. An account can't read any of its
# notifications if one's type isn't here, so removing one needs a migration deleting its rows.
NotificationType = Literal[
    # { team_id, team_name, who }: someone accepted an invite to your team
    "team_joined",
    # { event_id, event_name, team_name }: your entry has its full roster again
    "team_signed_up",
    # { event_id, event_name, team_name, have, need }: your entry lost a player; pick another (it
    # keeps its spot)
    "team_pending",
    # { event_id, event_name, team_name }: the bracket was published while your entry was still
    # short
    "entry_dropped",
    # { event_id, event_name, team_name? }: sign-ups closed and seeding started; team_name: your
    # team still needs players
    "sign_ups_closed",
    # { event_id, event_name, starts_at, reason }
    "event_delayed",
    # { event_id, event_name, location, starts_at, timezone }: a LAN has a new place; location: only
    # its city and state, as only those who run it see the address, or null if its place is only
    # text; timezone: null if it isn't known. The start can be earlier or later, or the same
    "event_moved",
    # { event_id, event_name, match_id, opponent }: you have a match to play
    "match_ready",
    # { event_id, event_name, match_id, opponent }: the other side reported a score - confirm yours
    "opponent_reported",
    # { event_id, event_name, match_id, opponent }: the two reports disagree; the host or an event
    # admin decides
    "score_disputed",
    # { event_id, event_name, match_id, opponent }: you were reported as a no-show
    "no_show_reported",
    # { event_id, event_name, issue_type, label, match_id, summary }: host and event admins:
    # something's in the Event Issue Queue
    "issue_opened",
    # { event_id, event_name, player }: your event admin invite was accepted
    "admin_joined",
    # { team_id, team_name }: you now own a team
    "team_ownership",
    # { event_id, event_name, amount_cents, placement }: your prize is in your Earnings
    "prize_paid",
    # { event_id, event_name, amount_cents }: host: your share is in your Earnings
    "host_payout",
    # { event_id, event_name, team_name, from, amount_cents }: your captain asks you to turn
    # Auto-Pay on
    "auto_pay_requested",
    # { event_id, event_name, team_name, amount_cents }: your Wallet paid Entry Fees: yours, or your
    # team's
    "entry_fee_paid",
    # { event_id, event_name, amount_cents }: an Entry Fee you paid is back in your Wallet
    "entry_refunded",
    # { event_id, event_name, reason }: reason: 'host', 'admin' or 'min_entrants' (too few entered)
    "event_cancelled",
    # { event_id, event_name, summary }: uSync Staff changed your event; summary: the message, which
    # never says who
    "staff_changed_event",
    # { event_id, event_name }: uSync Staff deleted it, so there's no page to open
    "event_deleted",
    # { event_id, event_name, event_path, contact_to_change }: uSync Staff approved your Event Claim,
    # so you own the listing; contact_to_change: only uSync can change its details, as it's a
    # platform or League Parent
    "event_claim_approved",
    # { event_id, event_name, event_path, reason }: uSync Staff rejected your Event Claim, or its
    # event was cancelled or deleted; reason: the text to show, which never says who; no event_path
    # once there's no page to link to
    "event_claim_rejected",
    # { event_id, event_name, event_path, reason }: uSync Staff undid the approval of your Event
    # Claim, so you don't own the listing any more; reason: as above
    "event_claim_undone",
    # { amount_cents }: your Deposit is in your Wallet
    "wallet_deposit",
    # { amount_cents }: a charged back Deposit left your Wallet below zero
    "wallet_frozen",
    # { amount_cents, reason }: uSync Staff added money, or took it (negative)
    "wallet_adjusted",
    # { amount_cents }: your Deposit and its fee went back to your card
    "deposit_refunded",
    # { amount_cents }: your Withdrawal is waiting for uSync Staff
    "withdrawal_requested",
    # { amount_cents }: uSync Staff sent it
    "withdrawal_completed",
    # { amount_cents, reason }: uSync Staff didn't send it; it's back in your Earnings
    "withdrawal_returned",
]

# Every field any notification type uses. Each one sets only some of them. Those about a listed event
# or platform also have its event_path, except event_deleted, as its page is gone, and a
# staff_changed_event about its bracket, which links to the bracket.
NotificationData = TypedDict(
    "NotificationData",
    {
        "event_id": str,
        "event_name": str,
        "event_path": str,
        "match_id": str,
        "opponent": str,
        "team_id": str,
        "team_name": str,
        "who": str,
        "from": str,
        "player": str,
        "have": int,
        "need": int,
        "starts_at": str | None,
        "timezone": str | None,
        "location": str | None,
        "reason": str,
        "issue_type": str,
        "label": str,
        "summary": str,
        "amount_cents": int | None,
        "placement": int | None,
        "contact_to_change": bool,
    },
    total=False,
)


class BracketFormats(Base):
    """
    SQL Alchemy model describing the bracket_formats table: the formats an event can use, as
    configuration (label, blurb, whether there's a single deciding final, the smallest field it
    can run with). How a format pairs entrants is code - one builder per key in
    app.services.bracket_engine - so adding a format is one row here plus one function there.
    Maintained by migrations only.
    """

    __tablename__ = "bracket_formats"

    key: Mapped[str] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column()
    description: Mapped[str] = mapped_column()
    has_final: Mapped[bool] = mapped_column()
    min_entrants: Mapped[int] = mapped_column(SmallInteger, default=2, server_default="2")
    enabled: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    # Offered for listed LAN brackets only, not on the hosts' list (temporary, until listed and
    # hosted events merge).
    listed_only: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class BracketEvents(Base):
    """
    SQL Alchemy model describing the bracket_events table: an event a host profile runs
    on uSync (a league, LAN or tournament) with its entries and bracket. Its identity is its
    `events` row (event_id), which has the facts every event has: its name, game, start and so on.

    Money (see GLOSSARY.md): entry_fee_cents is what one player pays (null = free); prize_funding
    is 'guaranteed' (the host pays guarantee_cents when sign-ups open) or 'entry_funded' (the prize
    pool is the event pool after the platform fee and host_cut_bps); payout_structure splits the
    prize pool by placement in basis points. Postgres checks the combination
    (ck_bracket_events_money) and the payout structure (payout_structure_valid). An event that
    ever held money is cancelled (events.cancelled_at), never deleted; events.host_profile_id is
    nulled if its host profile is deleted afterwards.

    Its bracket, seeds and matches are their own tables (brackets, bracket_seeds, bracket_matches).
    """

    __tablename__ = "bracket_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    public_id: Mapped[str] = mapped_column()
    # Deleting the event deletes its bracket. A bracket uSync staff built for a listed LAN's main
    # event has the LAN's own event.
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    # A title only exists for some games. The mode becomes required once modes are seeded.
    game_title_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_titles.id", ondelete="RESTRICT"), nullable=True
    )
    game_mode_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_modes.id", ondelete="RESTRICT"), nullable=True
    )
    # Required (by the API) once the game has rulesets; null for games without any.
    ruleset_id: Mapped[int | None] = mapped_column(
        ForeignKey("rulesets.id", ondelete="RESTRICT"), nullable=True
    )
    format: Mapped[str] = mapped_column(ForeignKey("bracket_formats.key", ondelete="RESTRICT"))
    best_of: Mapped[int] = mapped_column()
    final_best_of: Mapped[int | None] = mapped_column(nullable=True)
    # Groups + Double Elimination only: how many groups, and the best of their matches (best_of
    # and final_best_of then apply to the double elimination bracket).
    group_count: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    group_best_of: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    max_entrants: Mapped[int | None] = mapped_column(nullable=True)
    min_entrants: Mapped[int | None] = mapped_column(nullable=True)
    platform: Mapped[str] = mapped_column(default="pc_allowed", server_default=text("'pc_allowed'"))
    restrictions: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    location_type: Mapped[str] = mapped_column(default="online", server_default=text("'online'"))
    # Empty for a LAN: its venue is lan_events.location.
    venue: Mapped[str] = mapped_column(default="", server_default=text("''"))
    entry_fee: Mapped[str] = mapped_column(default="Free", server_default=text("'Free'"))
    prize: Mapped[str] = mapped_column(default="", server_default=text("''"))
    # Free-text rules from before rulesets. No longer written or shown; kept until a cleanup drops it.
    rules: Mapped[str] = mapped_column(default="", server_default=text("''"))
    registration_open: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    no_show_minutes: Mapped[int | None] = mapped_column(nullable=True)
    payments: Mapped[PaymentsData] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    signup_form: Mapped[SignupFormData] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    delays: Mapped[list[EventDelayData]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    entry_fee_cents: Mapped[int | None] = mapped_column(nullable=True)
    prize_funding: Mapped[str | None] = mapped_column(nullable=True)
    guarantee_cents: Mapped[int | None] = mapped_column(nullable=True)
    host_cut_bps: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # none_as_null: Python None is SQL NULL here, not the JSON value null (a free event has none).
    payout_structure: Mapped[list[int] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    platform_fee_bps: Mapped[int] = mapped_column(
        SmallInteger, default=500, server_default=text("500")
    )
    # Payout: due 24 hours after the standings last changed; paid_out_at once it's done (only
    # events with money pay out). A paid-out event is read-only, like a cancelled one.
    payout_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Always loaded with the bracket, as most code needs both.
    event: Mapped[Events] = relationship(lazy="joined", innerjoin=True)

    __table_args__ = (
        UniqueConstraint("public_id", name="uq_bracket_events_public_id"),
        UniqueConstraint("event_id", name="uq_bracket_events_event_id"),
        CheckConstraint(
            "platform IN ('pc_allowed', 'console_only')", name="ck_bracket_events_platform"
        ),
        CheckConstraint(
            "entry_fee_cents IS NULL OR entry_fee_cents BETWEEN 100 AND 50000",
            name="ck_bracket_events_entry_fee",
        ),
        CheckConstraint(
            "guarantee_cents IS NULL OR (guarantee_cents > 0 AND guarantee_cents % 100 = 0)",
            name="ck_bracket_events_guarantee",
        ),
        CheckConstraint(
            "host_cut_bps IS NULL OR host_cut_bps BETWEEN 0 AND 5000",
            name="ck_bracket_events_host_cut",
        ),
        CheckConstraint(
            "platform_fee_bps BETWEEN 0 AND 10000", name="ck_bracket_events_platform_fee"
        ),
        CheckConstraint(
            "payout_structure_valid(payout_structure)", name="ck_bracket_events_payout_structure"
        ),
        CheckConstraint(
            "(prize_funding IS NULL AND entry_fee_cents IS NULL AND guarantee_cents IS NULL AND host_cut_bps IS NULL AND payout_structure IS NULL)"
            " OR (prize_funding = 'entry_funded' AND entry_fee_cents IS NOT NULL AND guarantee_cents IS NULL AND host_cut_bps IS NOT NULL AND payout_structure IS NOT NULL)"
            " OR (prize_funding = 'guaranteed' AND guarantee_cents IS NOT NULL AND host_cut_bps IS NULL AND payout_structure IS NOT NULL)",
            name="ck_bracket_events_money",
        ),
        CheckConstraint(
            "entry_fee_cents IS NULL OR payments->'enabled' IS DISTINCT FROM 'true'::jsonb",
            name="ck_bracket_events_no_passes_with_fee",
        ),
        CheckConstraint(
            "paid_out_at IS NULL OR prize_funding IS NOT NULL", name="ck_bracket_events_paid_out"
        ),
        CheckConstraint(
            "(group_count IS NULL) = (group_best_of IS NULL)"
            " AND (group_count IS NULL OR group_count >= 2)"
            " AND (group_best_of IS NULL OR (group_best_of BETWEEN 1 AND 9 AND group_best_of % 2 = 1))",
            name="ck_bracket_events_group_stage",
        ),
        Index(
            "ix_bracket_events_payout_due",
            "payout_due_at",
            postgresql_where=text("payout_due_at IS NOT NULL AND paid_out_at IS NULL"),
        ),
    )


# Where a listed LAN bracket's entrant came from (BracketEntries.source); hosted entries have none.
BracketEntrySource = Literal["pass_order", "hand_added"]


class BracketEntries(Base):
    """
    SQL Alchemy model describing the bracket_entries table: one entrant in an event. Every entry is
    entered by a team's owner or captain, who picks the event's team size in players
    (bracket_entry_players). In a solo event (team size 1) a team can enter several of its players,
    one entry each, named after the player; in a team event a team enters once, named after it.
    "One entry per team" is checked by the API under the event's row lock, because a unique index
    can't see the event's team size. "One entry per player per event" is a unique index on
    bracket_entry_players.

    status is 'signed_up', or 'needs_players' once a picked player leaves the team before the
    bracket is published. Both hold a spot (every entry counts towards max_entrants; there's no
    waitlist). Entries still short when the bracket is published are dropped.

    team_id is never null for new hosted entries (the API checks it). A team can't be deleted
    while its bracket is live; deleted after the bracket finishes, it's nulled (not cascaded) so
    the entry and the bracket survive. profile_id is the profile that entered it, nulled the same
    way.

    Entrants of a listed LAN's bracket have a source instead:
    'pass_order' (pass_order_id is the paid pass order it came from, nulled if that order is
    deleted) or 'hand_added' by whoever runs the bracket. They have no team, profile or picked players; name
    and gamertags are their own copy, so edits never touch the pass order. Their names are
    unique per event ignoring case (uq_bracket_entries_listed_name). Only pass-order entrants can
    be excluded, which keeps them out of the bracket without deleting them.
    """

    __tablename__ = "bracket_entries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_events.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("teams.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column()
    status: Mapped[str] = mapped_column(default="signed_up", server_default=text("'signed_up'"))
    email: Mapped[str] = mapped_column(default="", server_default=text("''"))
    answers: Mapped[dict[str, str]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    pass_name: Mapped[str | None] = mapped_column(nullable=True)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    # How its entry fees are paid: 'team' (the captain, one payment) or 'each' (every picked
    # player, one payment each). Null in free events.
    pay_mode: Mapped[str | None] = mapped_column(nullable=True)
    source: Mapped[BracketEntrySource | None] = mapped_column(String, nullable=True)
    gamertags: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    pass_order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("event_registrations.id", ondelete="SET NULL"), nullable=True
    )
    excluded: Mapped[bool] = mapped_column(default=False, server_default=text("false"))

    __table_args__ = (
        CheckConstraint(
            "status IN ('signed_up', 'needs_players')", name="ck_bracket_entries_status"
        ),
        CheckConstraint(
            "pay_mode IS NULL OR pay_mode IN ('team', 'each')", name="ck_bracket_entries_pay_mode"
        ),
        CheckConstraint(
            "source IS NULL OR source IN ('pass_order', 'hand_added')",
            name="ck_bracket_entries_source",
        ),
        CheckConstraint("jsonb_typeof(gamertags) = 'array'", name="ck_bracket_entries_gamertags"),
        CheckConstraint(
            "pass_order_id IS NULL OR source = 'pass_order'", name="ck_bracket_entries_pass_order"
        ),
        CheckConstraint(
            "NOT excluded OR source = 'pass_order'", name="ck_bracket_entries_excluded"
        ),
        UniqueConstraint("pass_order_id", name="uq_bracket_entries_pass_order_id"),
        Index(
            "uq_bracket_entries_listed_name",
            "event_id",
            text("lower(name)"),
            unique=True,
            postgresql_where=text("source IS NOT NULL"),
        ),
    )


class EventStandings(Base):
    """
    SQL Alchemy model describing the event_standings table: every entrant's final placement once
    the bracket is complete (entrants can share one). Rewritten whenever a correction changes the
    standings, removed if the bracket reopens. prize_cents is what the entry won, filled in when
    the event pays out (null before that, and for free events).
    """

    __tablename__ = "event_standings"

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_events.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        primary_key=True,
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        primary_key=True,
    )
    placement: Mapped[int] = mapped_column(SmallInteger)
    prize_cents: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint("placement >= 1", name="ck_event_standings_placement"),
        CheckConstraint("prize_cents IS NULL OR prize_cents >= 0", name="ck_event_standings_prize"),
        Index("ix_event_standings_event_placement", "event_id", "placement"),
        Index("ix_event_standings_entry", "entry_id"),
    )


class BracketEntryPlayers(Base):
    """
    SQL Alchemy model describing the bracket_entry_players table: who plays for an entry in one
    event. For a team, the players its captain picked (team members when picked; checked by the
    API, not a foreign key, so a player leaving the team later doesn't rewrite the event's
    history). For a solo entry, the player themself.

    One row per player per event, whichever entry: a player can't play for two entrants in the
    same event. The captain can change the picks until the bracket is published; after that the
    event's roster is locked (the team itself never freezes).
    """

    __tablename__ = "bracket_entry_players"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_events.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED")
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("teams.id", ondelete="SET NULL"), nullable=True
    )
    profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("event_id", "profile_id", name="uq_bracket_entry_players_event_profile"),
    )


BracketStatus = Literal["draft", "published", "complete"]


class Brackets(Base):
    """
    SQL Alchemy model describing the brackets table: an event's bracket. One per event; reseeding
    a draft replaces it (its seeds and matches go with it).

    status: 'draft' (only the host, admins and uSync staff see it) -> 'published' (live: matches are played and
    the entrants' event rosters are locked) -> 'complete' (every match decided).
    """

    __tablename__ = "brackets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_events.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        unique=True,
    )
    format: Mapped[str] = mapped_column(ForeignKey("bracket_formats.key", ondelete="RESTRICT"))
    status: Mapped[BracketStatus] = mapped_column(
        String, default="draft", server_default=text("'draft'")
    )
    created_by_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('draft', 'published', 'complete')", name="ck_brackets_status"),
    )


class BracketSeeds(Base):
    """
    SQL Alchemy model describing the bracket_seeds table: each entrant's seed in a bracket (1 = top).
    """

    __tablename__ = "bracket_seeds"

    bracket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("brackets.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        primary_key=True,
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        primary_key=True,
    )
    seed: Mapped[int] = mapped_column(SmallInteger)

    __table_args__ = (
        UniqueConstraint("bracket_id", "seed", name="uq_bracket_seeds_bracket_seed"),
        CheckConstraint("seed >= 1", name="ck_bracket_seeds_seed"),
    )


PlayoffSide = Literal["winners", "losers"]


class BracketPlayoffSeeds(Base):
    """
    SQL Alchemy model describing the bracket_playoff_seeds table: a Groups + Double Elimination
    bracket's confirmed playoff seeding (ADR backend-0005). Each entrant's seed (1 = top) in the
    winners or losers bracket of its double elimination bracket. Written once when staff build
    the playoff bracket; the engine builds that bracket from these rows from then on.
    """

    __tablename__ = "bracket_playoff_seeds"

    bracket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("brackets.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        primary_key=True,
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        # Deleting a seeded entry alone would silently change the built playoff bracket. Checked
        # at commit (not RESTRICT) so deleting the event, which cascades to both, still works.
        ForeignKey(
            "bracket_entries.id", ondelete="NO ACTION", deferrable=True, initially="DEFERRED"
        ),
        primary_key=True,
    )
    side: Mapped[PlayoffSide] = mapped_column(Text)
    seed: Mapped[int] = mapped_column(SmallInteger)

    __table_args__ = (
        UniqueConstraint("bracket_id", "side", "seed", name="uq_bracket_playoff_seeds_side_seed"),
        CheckConstraint("side IN ('winners', 'losers')", name="ck_bracket_playoff_seeds_side"),
        CheckConstraint("seed >= 1", name="ck_bracket_playoff_seeds_seed"),
        Index("ix_bracket_playoff_seeds_entry", "entry_id"),
    )


MatchStatus = Literal["pending", "ready", "complete", "bye", "empty"]


class BracketMatches(Base):
    """
    SQL Alchemy model describing the bracket_matches table: one row per match, created when the
    bracket is published (elimination formats: every match up front, later ones waiting on
    earlier results; round robin: every round; swiss: each round once the one before is played).

    - code: the match's stable, readable id in its bracket ("r0m0", "l1m2", "gf1", "sw2m3", and
      "g0r1m0" for group 0's round 1), used in URLs and notifications.
    - stage: 'main' (single elim, round robin, swiss), 'winners' / 'losers' / 'grand' (double elim),
      'group' (the group stage of Groups + Double Elimination).
    - entry_a_id / entry_b_id: null until an earlier match decides who plays (status 'pending'),
      or for a bye (status 'bye').
    - score_a / score_b: games won by side A and side B, two integers rather than a "2:1" string
      so the database can check them and the API can validate best of without parsing.
    - next_match_id / next_slot: where the winner goes; loser_next_match_id / loser_next_slot:
      where the loser goes (double elim's losers bracket). Both are null when there's nowhere to
      go - a final, or any match in single elim (loser) / round robin / swiss (both).
    - status: 'pending' (waiting on earlier matches), 'ready' (both sides known, play it),
      'complete', 'bye' (one side advances unplayed), 'empty' (bye vs bye in a sparse bracket).
      Reports, disputes and no-shows are their own tables; locked = the result above can't be
      reported while a post-advancement dispute on the match that fed it is open.
    - ready_at: when both sides became known - the match's start, which the no-show timer
      counts from. completed_at: when it was decided - the 5 minute dispute window counts from it.
    """

    __tablename__ = "bracket_matches"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    bracket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("brackets.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    code: Mapped[str] = mapped_column()
    stage: Mapped[str] = mapped_column(default="main", server_default=text("'main'"))
    round: Mapped[int] = mapped_column(SmallInteger)
    slot: Mapped[int] = mapped_column(SmallInteger)
    best_of: Mapped[int] = mapped_column(SmallInteger)
    entry_a_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="SET NULL"), nullable=True, index=True
    )
    entry_b_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[MatchStatus] = mapped_column(
        String, default="pending", server_default=text("'pending'")
    )
    score_a: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    score_b: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    winner_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="SET NULL"), nullable=True
    )
    forfeit: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    locked: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # The current result came from a host / admin ruling. Rulings are final: no post-advancement dispute.
    ruled: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    next_match_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_matches.id", ondelete="SET NULL"), nullable=True
    )
    next_slot: Mapped[str | None] = mapped_column(nullable=True)
    loser_next_match_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_matches.id", ondelete="SET NULL"), nullable=True
    )
    loser_next_slot: Mapped[str | None] = mapped_column(nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("bracket_id", "code", name="uq_bracket_matches_bracket_code"),
        CheckConstraint(
            "stage IN ('main', 'winners', 'losers', 'grand', 'group')",
            name="ck_bracket_matches_stage",
        ),
        CheckConstraint(
            "status IN ('pending', 'ready', 'complete', 'bye', 'empty')",
            name="ck_bracket_matches_status",
        ),
        # A link to the next match always says which side of it ('a' or 'b') this match's winner /
        # loser fills, and a side is never given without a match.
        CheckConstraint(
            "(next_match_id IS NULL) = (next_slot IS NULL) AND (next_slot IS NULL OR next_slot IN ('a', 'b'))",
            name="ck_bracket_matches_next_slot",
        ),
        CheckConstraint(
            "(loser_next_match_id IS NULL) = (loser_next_slot IS NULL) AND (loser_next_slot IS NULL OR loser_next_slot IN ('a', 'b'))",
            name="ck_bracket_matches_loser_next_slot",
        ),
        CheckConstraint("score_a >= 0 AND score_b >= 0", name="ck_bracket_matches_scores"),
        CheckConstraint(
            "best_of BETWEEN 1 AND 9 AND best_of % 2 = 1", name="ck_bracket_matches_best_of"
        ),
    )


class MatchReports(Base):
    """
    SQL Alchemy model describing the match_reports table: a side's report of a match's score.
    One per side per match; clearing a match deletes its reports so both sides can report again.
    Two reports with the same winner decide the match; different winners open a dispute.
    """

    __tablename__ = "match_reports"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    match_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_matches.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED")
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED")
    )
    reported_by_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True
    )
    score_a: Mapped[int] = mapped_column(SmallInteger)
    score_b: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("match_id", "entry_id", name="uq_match_reports_match_entry"),
        CheckConstraint(
            "score_a >= 0 AND score_b >= 0 AND score_a <> score_b", name="ck_match_reports_scores"
        ),
    )


DecisionAction = Literal["award", "forfeit", "clear", "uphold", "revert"]
# Only a match that's ready or complete can be ruled on, and a ruling leaves it one of the two. No
# database constraint says so: matches.py refuses to record anything else.
RuledMatchStatus = Literal["ready", "complete"]


class MatchDecisions(Base):
    """
    SQL Alchemy model describing the match_decisions table: every host, admin or uSync staff ruling on a match,
    for the audit trail and so a ruling can be reverted. prev_* is the match's result just before
    the ruling and new_* just after - e.g. awarding Bravo a 2-1 win over a disputed match records
    prev (ready, no scores, no winner) and new (complete, 2-1, Bravo). Reverting puts prev_* back.

    action: 'award' (set the result), 'forfeit' (award after a no-show), 'clear' (reset the match
    so it's played or reported again), 'uphold' (a post-advancement dispute was wrong: unlock),
    'revert' (undo an earlier decision; reverts_decision_id points at it).
    """

    __tablename__ = "match_decisions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    match_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_matches.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    decided_by_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[DecisionAction] = mapped_column(String)
    issue_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("event_issues.id", ondelete="SET NULL"), nullable=True
    )
    reverts_decision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("match_decisions.id", ondelete="SET NULL"), nullable=True
    )
    prev_status: Mapped[RuledMatchStatus] = mapped_column(String)
    prev_score_a: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    prev_score_b: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    prev_winner_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="SET NULL"), nullable=True
    )
    new_status: Mapped[RuledMatchStatus] = mapped_column(String)
    new_score_a: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    new_score_b: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    new_winner_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint(
            "action IN ('award', 'forfeit', 'clear', 'uphold', 'revert')",
            name="ck_match_decisions_action",
        ),
    )


class EventIssues(Base):
    """
    SQL Alchemy model describing the event_issues table: the per-event admin queue. Anything that
    needs the host or an admin to step in - a disputed score, a one-sided report left 5 minutes,
    a no-show, a post-advancement dispute, a stalled match nobody has reported - is a row here, and the host and admins are notified.
    Only they can see an event's queue. Oldest first.

    status: 'open' (in the queue) -> 'claimed' (someone pressed "go to issue"; shown as claimed
    and back to 'open' if not closed within 10 minutes) -> 'dismissed' or 'resolved'. Closing
    always beats claiming: a claim only applies to an open issue, a dismissal to an open or
    claimed one, each as one atomic UPDATE, so two admins can't both win. An issue whose match
    has since been decided is resolved automatically (closed_by is null for the system).

    raised_by_entry_id: the side that raised it (null for ones the system raises). A side can
    raise one post-advancement dispute per match (partial unique index below).
    """

    __tablename__ = "event_issues"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_events.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED")
    )
    match_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_matches.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        nullable=True,
        index=True,
    )
    type: Mapped[str] = mapped_column()
    raised_by_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bracket_entries.id", ondelete="SET NULL"), nullable=True
    )
    data: Mapped[IssueData] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(default="open", server_default=text("'open'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    claimed_by_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_by_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "type IN ('dispute', 'one_sided_report', 'no_show', 'post_advancement_dispute', 'stalled_match', 'admin_requested')",
            name="ck_event_issues_type",
        ),
        CheckConstraint(
            "status IN ('open', 'claimed', 'dismissed', 'resolved')", name="ck_event_issues_status"
        ),
        Index("ix_event_issues_queue", "event_id", "status", "created_at"),
        Index(
            "uq_event_issues_one_dispute_per_side",
            "match_id",
            "raised_by_entry_id",
            unique=True,
            postgresql_where=text("type = 'post_advancement_dispute'"),
        ),
        Index(
            "uq_event_issues_open_per_match_type",
            "match_id",
            "type",
            unique=True,
            postgresql_where=text(
                "status IN ('open', 'claimed') AND type <> 'post_advancement_dispute'"
            ),
        ),
    )


class EventIssueActions(Base):
    """
    SQL Alchemy model describing the event_issue_actions table: who did what to a queue item and
    when ('claim', 'release' - the 10 minutes ran out, 'dismiss', 'resolve', 'auto_resolve').
    profile_id is null for the system, and for uSync staff, who are in the admin audit log.
    """

    __tablename__ = "event_issue_actions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    issue_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("event_issues.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint(
            "action IN ('claim', 'release', 'dismiss', 'resolve', 'auto_resolve')",
            name="ck_event_issue_actions_action",
        ),
    )


class BracketEventAdmins(Base):
    """
    SQL Alchemy model describing the bracket_event_admins table: profiles the host invited to help
    run an event. Once accepted, an admin can do everything the host can except delete the event
    or change its admins.
    """

    __tablename__ = "bracket_event_admins"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bracket_events.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        index=True,
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("profiles.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(default="pending", server_default=text("'pending'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("event_id", "profile_id", name="uq_bracket_event_admins"),
        CheckConstraint("status IN ('pending', 'accepted')", name="ck_bracket_event_admins_status"),
    )


class Notifications(Base):
    """
    SQL Alchemy model describing the notifications table: things that need an account's attention
    (team invites are their own table; these are everything else - delays, matches, disputes, ...).
    `data` holds what the frontend needs to render and link it (event id and name, team, who).
    """

    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[NotificationType] = mapped_column(String)
    data: Mapped[NotificationData] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    read: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # When it was read (or dismissed). Read notifications are deleted 90 days after this.
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    __table_args__ = (Index("ix_notifications_account_created", "account_id", "created_at"),)
