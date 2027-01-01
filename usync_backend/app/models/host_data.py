import uuid
from datetime import date, datetime
from typing import Literal

from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    case,
    column,
    exists,
    func,
    or_,
    select,
    table,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import (
    Mapped,
    MappedSQLExpression,
    column_property,
    mapped_column,
    relationship,
)

from app.models.base import Base
from app.models.games import Games
from app.models.users import Profiles, UsersParent

# Which kind an event is. Null for what isn't an event: listed platforms and league parents.
Hosting = Literal["listed", "hosted"]

# Where a listed tournament's players can be from. ALL is never combined with another.
Region = Literal["ALL", "NA", "USA", "EU", "UK", "APAC", "OCE", "SA", "ME"]
# WAGER and XP (head-to-head) are listed platforms. db-tools writes them, in capitals.
EventType = Literal["league", "lan", "tournament", "league_parent", "WAGER", "XP"]
# Who cancelled the event, min_entrants being the sweeper, for too few entrants.
CancelReason = Literal["host", "min_entrants", "admin"]
PrizeBasis = Literal["guaranteed", "entrant_based"]
# The seasons a league can run in, in the order of the year.
Season = Literal["spring", "summer", "fall", "winter"]
# How good a LAN's pin is. An approximate match is one the host picked that's vaguer than a building
# or venue, such as a street. The rest are for a city entered by hand, which waits for the sweeper to
# look it up.
PinState = Literal["exact", "approximate_match", "city", "waiting", "city_not_found"]

# LeagueEvents' table, for Events, which is defined before it.
_LEAGUES = table("league_events", column("event_id"), column("seasons"), column("seasonality"))


def _verified_through_host(
    host_profile_id: Mapped[uuid.UUID | None] | ColumnElement[uuid.UUID | None],
    own_flag: Mapped[bool],
) -> MappedSQLExpression[bool]:
    """
    Whether a listing shows the Verified badge, for queries and loaded rows alike: with a host, while
    its host is verified. Worked out on each load, so it follows its host's verification with nothing
    to update on it.

    ::param own_flag only counts without a host
    """

    return column_property(
        case(
            (host_profile_id.is_(None), own_flag),
            else_=select(UsersParent.verified)
            .join(Profiles, Profiles.account_id == UsersParent.id)
            .where(Profiles.id == host_profile_id)
            .correlate_except(Profiles, UsersParent)
            .scalar_subquery(),
        ),
        # Or saving any change to a loaded row would unload this, and async code can't fetch it
        # again when it's next read.
        expire_on_flush=False,
    )


class Events(Base):
    """
    SQL Alchemy model describing the events table: every event's identity, and the facts listed and
    hosted events share (ADR 0002). Listed platforms and league parents keep theirs in their own
    tables, so for them everything but the id, owner and type is empty. The checks say what each
    kind of event must have.
    """

    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, unique=True, default=uuid.uuid4)
    # The event owner: the account that can manage the event. Null until someone claims a listing.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    event_type: Mapped[EventType] = mapped_column(String)
    hosting: Mapped[Hosting | None] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    # The profile shown as the host. Unlike the owner, it gives nobody access.
    host_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("profiles.id", ondelete="SET NULL"), index=True
    )
    # The approved Event Claim the owner came from. Null for one who posted the event. Always cleared with
    # the owner.
    approved_claim_id: Mapped[uuid.UUID | None] = mapped_column(
        # use_alter, as event_claims points at this table too.
        ForeignKey(
            "event_claims.id",
            name="events_approved_claim_id_fkey",
            ondelete="SET NULL",
            use_alter=True,
        )
    )
    # Null for a convention.
    game_id: Mapped[int | None] = mapped_column(
        SmallInteger, ForeignKey("games.id", ondelete="RESTRICT"), index=True
    )
    # With its leading slash.
    path: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The last day, in `timezone` (an IANA name, such as America/New_York), which is a LAN's venue's.
    end_date: Mapped[date | None] = mapped_column()
    timezone: Mapped[str | None] = mapped_column(Text)
    team_size: Mapped[int | None] = mapped_column()
    description: Mapped[str] = mapped_column(Text, default="", server_default=text("''"))
    details: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default=text("'{}'")
    )
    external_url: Mapped[str | None] = mapped_column(Text)
    header_img: Mapped[str] = mapped_column(
        Text, default="pending", server_default=text("'pending'")
    )
    banner_img: Mapped[str] = mapped_column(
        Text, default="pending", server_default=text("'pending'")
    )
    seo_title: Mapped[str | None] = mapped_column(Text)
    seo_description: Mapped[str | None] = mapped_column(Text)
    # Only counts for an event with no host. Read `is_verified` instead.
    verified: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # Unused, and dropped by a later migration: event_lifecycle works out which are Past Events.
    archived: Mapped[bool] = mapped_column(server_default=text("false"))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[CancelReason | None] = mapped_column(Text)
    # What a listed event's page says it costs and pays. Hosted events' money is on bracket_events.
    entry_fee_cents: Mapped[int | None] = mapped_column()
    prize_cents: Mapped[int | None] = mapped_column()
    prize_basis: Mapped[PrizeBasis | None] = mapped_column(Text)
    fee_details: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default=text("'{}'")
    )
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    # Whether it's a Verified Event.
    is_verified: Mapped[bool] = _verified_through_host(host_profile_id, verified)

    # Whether it's a Seasonal League, which one with old season text is too. Worked out on each load,
    # like is_verified.
    is_seasonal: Mapped[bool] = column_property(
        exists()
        .where(
            _LEAGUES.c.event_id == id,
            or_(_LEAGUES.c.seasons != text("'{}'"), _LEAGUES.c.seasonality.is_not(None)),
        )
        .correlate_except(_LEAGUES),
        expire_on_flush=False,
    )

    # "raise", because a query that forgot to load it can't fetch it later in async code.
    game: Mapped[Games | None] = relationship(lazy="raise")

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('league', 'lan', 'tournament', 'league_parent', 'WAGER', 'XP')",
            name="ck_events_event_type",
        ),
        CheckConstraint(
            "(event_type IN ('league', 'lan', 'tournament')) = (hosting IS NOT NULL)"
            " AND (hosting IS NULL OR hosting IN ('listed', 'hosted'))",
            name="ck_events_hosting",
        ),
        CheckConstraint(
            "hosting IS NULL OR coalesce(btrim(name), '') <> ''", name="ck_events_name"
        ),
        CheckConstraint(
            "hosting IS NULL OR (path IS NOT NULL AND path LIKE '/_%'"
            " AND lower(btrim(path, '/')) NOT IN ('all', 'call-of-duty-tournaments'))",
            name="ck_events_path",
        ),
        CheckConstraint(
            "hosting IS NULL OR game_id IS NOT NULL OR (event_type = 'lan' AND hosting = 'listed')",
            name="ck_events_game",
        ),
        CheckConstraint(
            "hosting IS NULL OR (hosting = 'listed' AND coalesce(btrim(external_url), '') <> '')"
            " OR (hosting = 'hosted' AND external_url IS NULL)",
            name="ck_events_external_url",
        ),
        CheckConstraint(
            "hosting IS NULL OR ("
            "(starts_at IS NOT NULL OR (event_type = 'league' AND hosting = 'listed'))"
            " AND (event_type <> 'lan' OR hosting = 'hosted'"
            " OR (end_date IS NOT NULL AND timezone IS NOT NULL)))",
            name="ck_events_dates",
        ),
        CheckConstraint(
            "starts_at IS NULL OR end_date IS NULL"
            " OR (timezone IS NOT NULL AND end_date >= (starts_at AT TIME ZONE timezone)::date)",
            name="ck_events_end_date",
        ),
        CheckConstraint(
            "(team_size IS NULL OR team_size BETWEEN 1 AND 10)"
            " AND (hosting IS DISTINCT FROM 'hosted' OR team_size IS NOT NULL)",
            name="ck_events_team_size",
        ),
        CheckConstraint(
            "(cancel_reason IS NULL OR cancel_reason IN ('host', 'min_entrants', 'admin'))"
            " AND (cancel_reason IS NULL OR cancelled_at IS NOT NULL)"
            " AND (hosting IS DISTINCT FROM 'hosted'"
            " OR (cancelled_at IS NULL) = (cancel_reason IS NULL))",
            name="ck_events_cancelled",
        ),
        CheckConstraint(
            "(entry_fee_cents IS NULL OR entry_fee_cents >= 0)"
            " AND (prize_cents IS NULL OR prize_cents >= 0)"
            " AND (prize_cents IS NULL) = (prize_basis IS NULL)"
            " AND (prize_basis IS NULL OR prize_basis IN ('guaranteed', 'entrant_based'))"
            " AND (hosting IS DISTINCT FROM 'hosted'"
            " OR (entry_fee_cents IS NULL AND prize_cents IS NULL AND fee_details = '{}'))",
            name="ck_events_listed_money",
        ),
        # Only for tournament_events' foreign key, as id is already unique.
        UniqueConstraint("id", "event_type", "hosting", name="uq_events_id_event_type_hosting"),
        Index(
            "uq_events_lan_path", "path", unique=True, postgresql_where=text("event_type = 'lan'")
        ),
        Index(
            "uq_events_tournament_path",
            "path",
            unique=True,
            postgresql_where=text("event_type = 'tournament'"),
        ),
        Index(
            "uq_events_league_game_path",
            "game_id",
            "path",
            unique=True,
            postgresql_where=text("event_type = 'league'"),
        ),
        Index(
            "ix_events_approved_claim_id",
            "approved_claim_id",
            postgresql_where=text("approved_claim_id IS NOT NULL"),
        ),
        # What a game's page lists (discover), soonest first.
        Index(
            "ix_events_discover",
            "game_id",
            "event_type",
            "starts_at",
            postgresql_where=text("hosting = 'hosted' AND cancel_reason IS NULL"),
        ),
    )


class LanEvents(Base):
    """
    SQL Alchemy model describing the lan_events table: what only a LAN has. Everything else is on
    its event.
    """

    __tablename__ = "lan_events"

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id"), primary_key=True, unique=True
    )
    # What pages show, such as "Columbus, OH".
    location: Mapped[str] = mapped_column()
    # As the host typed it, and as the map has it. Only for those who may see_address: never in a
    # public response. Both are empty, like pin_state, for a LAN whose place is only free text.
    typed_address: Mapped[str | None] = mapped_column(Text)
    matched_address: Mapped[str | None] = mapped_column(Text)
    pin_state: Mapped[PinState | None] = mapped_column(Text)
    drop_val: Mapped[bool] = mapped_column(server_default=text("true"))
    lat: Mapped[float | None] = mapped_column()
    long: Mapped[float | None] = mapped_column()
    usync_pass: Mapped[bool] = mapped_column(default=False, server_default=text("false"))

    event: Mapped[Events] = relationship(lazy="raise")

    __table_args__ = (
        CheckConstraint(
            "pin_state IS NULL OR pin_state IN"
            " ('exact', 'approximate_match', 'city', 'waiting', 'city_not_found')",
            name="ck_lan_events_pin_state",
        ),
        CheckConstraint(
            "(typed_address IS NULL) = (pin_state IS NULL)"
            " AND (matched_address IS NOT NULL)"
            " = coalesce(pin_state IN ('exact', 'approximate_match'), false)",
            name="ck_lan_events_address",
        ),
        CheckConstraint(
            "pin_state IS NULL"
            " OR (pin_state IN ('exact', 'approximate_match', 'city'))"
            " = (lat IS NOT NULL AND long IS NOT NULL)",
            name="ck_lan_events_pin",
        ),
    )


class TournamentEvents(Base):
    """
    SQL Alchemy model describing the tournament_events table: a listed tournament's match settings.
    A hosted tournament's are on bracket_events. Converting a tournament to hosted has to delete
    its row here before changing `hosting`, or the database refuses the change.
    """

    __tablename__ = "tournament_events"

    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # Always these values, so the foreign key only accepts a listed tournament.
    event_type: Mapped[str] = mapped_column(Computed("'tournament'", persisted=True))
    hosting: Mapped[Hosting] = mapped_column(Text, Computed("'listed'", persisted=True))
    best_of: Mapped[int] = mapped_column()
    # A title only exists for some games.
    game_title_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_titles.id", ondelete="RESTRICT")
    )
    game_mode_id: Mapped[int | None] = mapped_column(
        ForeignKey("game_modes.id", ondelete="RESTRICT")
    )
    # USA is for events only open to the United States; NA includes Canada.
    regions: Mapped[list[Region]] = mapped_column(ARRAY(Text))
    platform: Mapped[str] = mapped_column(
        Text, default="pc_allowed", server_default=text("'pc_allowed'")
    )
    # Each a SkillLevel (schemas/event_drafts.py), but older tournaments can have others.
    skills: Mapped[list[str]] = mapped_column(ARRAY(Text))

    __table_args__ = (
        ForeignKeyConstraint(
            ["event_id", "event_type", "hosting"],
            ["events.id", "events.event_type", "events.hosting"],
            name="tournament_events_listed_tournament_fkey",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "best_of BETWEEN 1 AND 9 AND best_of % 2 = 1", name="ck_tournament_events_best_of"
        ),
        CheckConstraint(
            "platform IN ('pc_allowed', 'console_only')", name="ck_tournament_events_platform"
        ),
        CheckConstraint(
            "regions <@ ARRAY['ALL', 'NA', 'USA', 'EU', 'UK', 'APAC', 'OCE', 'SA', 'ME']"
            " AND cardinality(regions) > 0"
            " AND ('ALL' <> ALL (regions) OR cardinality(regions) = 1)",
            name="ck_tournament_events_regions",
        ),
        CheckConstraint(
            "cardinality(skills) > 0"
            " AND array_position(skills, NULL) IS NULL"
            " AND '' <> ALL (skills)",
            name="ck_tournament_events_skills",
        ),
    )


class EventDrafts(Base):
    """
    SQL Alchemy model describing the event_drafts table: events their owner hasn't published yet.
    They aren't in `events`, so no listing can show one by mistake (ADR 0002).
    """

    __tablename__ = "event_drafts"

    # Becomes the event's id when it's published.
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Whatever the host has filled in so far, so nothing in it can be relied on.
    form: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint("jsonb_typeof(form) = 'object'", name="ck_event_drafts_form"),
    )


def _host_profile_of(listing_id: Mapped[uuid.UUID]) -> ColumnElement[uuid.UUID | None]:
    """The host of a listing that keeps its facts in its own table, which is on its event."""

    return (
        select(Events.host_profile_id)
        .where(Events.id == listing_id)
        .correlate_except(Events)
        .scalar_subquery()
    )


class LeagueParentEvents(Base):
    """
    SQL Alchemy model describing the league_parent_events table.
    """

    __tablename__ = "league_parent_events"
    __table_args__ = (UniqueConstraint("game", "path", name="uq_league_parent_events_game_path"),)

    id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id"), primary_key=True, unique=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(unique=True)
    banner_img: Mapped[str] = mapped_column(default="pending")
    header_img: Mapped[str] = mapped_column(default="pending", server_default=text("'pending'"))
    # Only counts without a host. Read `is_verified` instead.
    verified: Mapped[bool] = mapped_column(default=False)
    game: Mapped[str] = mapped_column()
    path: Mapped[str] = mapped_column()
    is_hs: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    is_college: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    drop_val: Mapped[bool] = mapped_column(server_default=text("true"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    seo_title: Mapped[str | None] = mapped_column()
    seo_description: Mapped[str | None] = mapped_column()

    is_verified: Mapped[bool] = _verified_through_host(_host_profile_of(id), verified)


class LeagueEvents(Base):
    """
    SQL Alchemy model describing the league_events table: what only a league has. Everything else is
    on its event.
    """

    __tablename__ = "league_events"

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id"), primary_key=True, unique=True
    )
    seasons: Mapped[list[Season]] = mapped_column(
        ARRAY(Text), default=list, server_default=text("'{}'")
    )
    # Old text such as "Multiple Seasons Annually", on leagues from before `seasons` that nobody has
    # given seasons or a start since. New leagues can't have it.
    seasonality: Mapped[str | None] = mapped_column()
    region: Mapped[str] = mapped_column()
    # Only for sizes that aren't one number, such as "2v2 / 3v3". The rest are on the event.
    team_size: Mapped[str | None] = mapped_column()
    drop_val: Mapped[bool] = mapped_column(server_default=text("true"))
    group: Mapped[str | None] = mapped_column(ForeignKey("league_parent_events.name"), default=None)
    is_hs: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    is_college: Mapped[bool] = mapped_column(default=False, server_default=text("false"))

    event: Mapped[Events] = relationship(lazy="raise")

    __table_args__ = (
        CheckConstraint(
            "seasons <@ ARRAY['spring', 'summer', 'fall', 'winter']",
            name="ck_league_events_seasons",
        ),
        CheckConstraint(
            "seasons = '{}' OR seasonality IS NULL", name="ck_league_events_season_text"
        ),
    )


class XpEvents(Base):
    """
    SQL Alchemy model describing the xp_events table. AKA Head-to-Head events.
    """

    __tablename__ = "xp_events"
    __table_args__ = (UniqueConstraint("game", "path", name="uq_xp_events_game_path"),)

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id"), primary_key=True, unique=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column()
    details: Mapped[list[str]] = mapped_column(ARRAY(String), default=[])
    restrictions: Mapped[dict[str, str | list[str]]] = mapped_column(JSONB, default=dict)
    fee_details: Mapped[list[str]] = mapped_column(ARRAY(String), default=[], server_default="'{}'")
    availability: Mapped[list[str]] = mapped_column(ARRAY(String), default=[])
    url: Mapped[str] = mapped_column()
    header_img: Mapped[str] = mapped_column(default="pending")
    banner_img: Mapped[str] = mapped_column(default="pending")
    # Only counts without a host. Read `is_verified` instead.
    verified: Mapped[bool] = mapped_column(default=False)
    game: Mapped[str] = mapped_column()
    drop_val: Mapped[bool] = mapped_column(server_default=text("true"))
    path: Mapped[str] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    seo_title: Mapped[str | None] = mapped_column()
    seo_description: Mapped[str | None] = mapped_column()

    is_verified: Mapped[bool] = _verified_through_host(_host_profile_of(event_id), verified)


class WagerEvents(Base):
    """
    SQL Alchemy model describing the wager_events table.
    """

    __tablename__ = "wager_events"
    __table_args__ = (UniqueConstraint("game", "path", name="uq_wager_events_game_path"),)

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id"), primary_key=True, unique=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column()
    fee_details: Mapped[list[str]] = mapped_column(ARRAY(String), default=[])
    details: Mapped[list[str]] = mapped_column(ARRAY(String), default=[])
    restrictions: Mapped[dict[str, str | list[str]]] = mapped_column(JSONB, default=dict)
    availability: Mapped[list[str]] = mapped_column(ARRAY(String), default=[])
    url: Mapped[str] = mapped_column()
    header_img: Mapped[str] = mapped_column(default="pending")
    banner_img: Mapped[str] = mapped_column(default="pending")
    # Only counts without a host. Read `is_verified` instead.
    verified: Mapped[bool] = mapped_column(default=False)
    game: Mapped[str] = mapped_column()
    drop_val: Mapped[bool] = mapped_column(server_default=text("true"))
    path: Mapped[str] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    seo_title: Mapped[str | None] = mapped_column()
    seo_description: Mapped[str | None] = mapped_column()

    is_verified: Mapped[bool] = _verified_through_host(_host_profile_of(event_id), verified)


# Listings that keep all their facts in their own table.
type ListedEvent = LeagueParentEvents | WagerEvents | XpEvents
