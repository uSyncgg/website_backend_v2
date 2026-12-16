"""Move what leagues share with every event onto events, and end pending for every listing

Revision ID: c7a93e5d1b84
Revises: f2c9a4d7b816
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002: a league's shared facts move to its events row, as listed LANs' did.
Leagues have no start time, as theirs was never recorded. A size like 5v5 becomes the event's team
size and is cleared from league_events; a range such as "2v2 / 3v3", or any other text, stays there
and the event's team size stays empty. Each size is therefore stored in one place only.

League parents get their own event type, league_parent, as they aren't leagues: they, wagers and
head-to-head keep their facts in their own tables and have no hosting. With that done, events only
accepts the types uSync knows.

Listings are published as soon as they exist, so no listing is pending any more. The old columns stay
until a later migration drops them, but they're optional, as nothing writes them any more.

It stops, changing nothing, and lists the events it can't convert.

The downgrade copies the facts back. What it can't restore exactly: every listing without a status
becomes approved, leagues' cancellations, hosts and other facts league_events has nowhere to keep are
lost, and the events rows of leagues keep the leagues' updated_at.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7a93e5d1b84"
down_revision: str | Sequence[str] | None = "f2c9a4d7b816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Listings that keep their facts in their own table, and only lose their status.
OTHER_LISTINGS = ("league_parent_events", "wager_events", "xp_events")

# What stops the migration, and a query for the ids of the events it's true of.
STOPS = {
    "leagues that are still pending": """
        SELECT event_id FROM public.league_events WHERE status = 'pending'
    """,
    "league parents that are still pending": """
        SELECT id FROM public.league_parent_events WHERE status = 'pending'
    """,
    "wagers that are still pending": """
        SELECT event_id FROM public.wager_events WHERE status = 'pending'
    """,
    "head-to-head listings that are still pending": """
        SELECT event_id FROM public.xp_events WHERE status = 'pending'
    """,
    "leagues whose game isn't in games": """
        SELECT event_id FROM public.league_events
        WHERE game NOT IN (SELECT name FROM public.games)
    """,
    "leagues whose path is reserved or has no leading slash": """
        SELECT event_id FROM public.league_events
        WHERE path NOT LIKE '/_%' OR lower(btrim(path, '/')) IN ('all', 'call-of-duty-tournaments')
    """,
    "leagues with no name or external URL": """
        SELECT event_id FROM public.league_events WHERE btrim(name) = '' OR btrim(url) = ''
    """,
    "events of an unknown type": """
        SELECT id FROM public.events
        WHERE event_type NOT IN ('league', 'lan', 'tournament', 'WAGER', 'XP')
            AND id NOT IN (
                SELECT event_id FROM public.league_events
                UNION ALL SELECT id FROM public.league_parent_events
            )
    """,
}


def upgrade() -> None:
    stop_if_anything_cant_be_converted()
    make_old_columns_optional()
    # Off, or it would replace the updated_at values being copied.
    op.execute("ALTER TABLE public.events DISABLE TRIGGER trg_events_updated_at")
    move_leagues()
    op.execute(
        """
        UPDATE public.events SET event_type = 'league_parent'
        WHERE id IN (SELECT id FROM public.league_parent_events)
        """
    )
    op.execute("ALTER TABLE public.events ENABLE TRIGGER trg_events_updated_at")
    op.execute(
        """
        ALTER TABLE public.events ADD CONSTRAINT ck_events_event_type CHECK (
            event_type IN ('league', 'lan', 'tournament', 'league_parent', 'WAGER', 'XP')
        )
        """
    )


def stop_if_anything_cant_be_converted() -> None:
    problems = []
    for problem, query in STOPS.items():
        event_ids = sorted(str(event_id) for event_id in op.get_bind().scalars(sa.text(query)))
        if event_ids:
            problems.append(f"{problem}: {', '.join(event_ids)}")
    if problems:
        raise ValueError("Nothing was changed. Fix these first:\n- " + "\n- ".join(problems))


def make_old_columns_optional() -> None:
    op.execute(
        """
        ALTER TABLE public.league_events
            ALTER COLUMN name DROP NOT NULL,
            ALTER COLUMN details DROP NOT NULL,
            ALTER COLUMN team_size DROP NOT NULL,
            ALTER COLUMN fee_details DROP NOT NULL,
            ALTER COLUMN url DROP NOT NULL,
            ALTER COLUMN header_img DROP NOT NULL,
            ALTER COLUMN banner_img DROP NOT NULL,
            ALTER COLUMN status DROP NOT NULL,
            ALTER COLUMN verified DROP NOT NULL,
            ALTER COLUMN game DROP NOT NULL,
            ALTER COLUMN path DROP NOT NULL,
            ALTER COLUMN updated_at DROP NOT NULL
        """
    )
    for table in OTHER_LISTINGS:
        op.execute(f"ALTER TABLE public.{table} ALTER COLUMN status DROP NOT NULL")


def move_leagues() -> None:
    op.execute(
        r"""
        UPDATE public.events
        SET event_type = 'league',
            hosting = 'listed',
            name = league.name,
            game_id = games.id,
            path = league.path,
            -- 1 to 10 a side, the same on both sides.
            team_size = substring(league.team_size FROM '^(10|[1-9])v\1$')::integer,
            details = league.details,
            external_url = league.url,
            header_img = league.header_img,
            banner_img = league.banner_img,
            seo_title = league.seo_title,
            seo_description = league.seo_description,
            verified = league.verified,
            fee_details = league.fee_details,
            updated_at = league.updated_at
        FROM public.league_events AS league
        JOIN public.games ON games.name = league.game
        WHERE events.id = league.event_id
        """
    )
    op.execute("ALTER TABLE public.league_events DISABLE TRIGGER trg_league_events_updated_at")
    op.execute(
        """
        UPDATE public.league_events AS league
        SET team_size = NULL
        FROM public.events
        WHERE events.id = league.event_id AND events.team_size IS NOT NULL
        """
    )
    op.execute("ALTER TABLE public.league_events ENABLE TRIGGER trg_league_events_updated_at")


def downgrade() -> None:
    op.execute("ALTER TABLE public.events DROP CONSTRAINT ck_events_event_type")
    copy_leagues_back()
    for table in OTHER_LISTINGS:
        op.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER trg_{table}_updated_at")
        op.execute(f"UPDATE public.{table} SET status = 'approved' WHERE status IS NULL")
        op.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER trg_{table}_updated_at")
        op.execute(f"ALTER TABLE public.{table} ALTER COLUMN status SET NOT NULL")
    op.execute(
        """
        ALTER TABLE public.league_events
            ALTER COLUMN name SET NOT NULL,
            ALTER COLUMN details SET NOT NULL,
            ALTER COLUMN team_size SET NOT NULL,
            ALTER COLUMN fee_details SET NOT NULL,
            ALTER COLUMN url SET NOT NULL,
            ALTER COLUMN header_img SET NOT NULL,
            ALTER COLUMN banner_img SET NOT NULL,
            ALTER COLUMN status SET NOT NULL,
            ALTER COLUMN verified SET NOT NULL,
            ALTER COLUMN game SET NOT NULL,
            ALTER COLUMN path SET NOT NULL,
            ALTER COLUMN updated_at SET NOT NULL
        """
    )
    empty_events_rows()


def copy_leagues_back() -> None:
    op.execute("ALTER TABLE public.league_events DISABLE TRIGGER trg_league_events_updated_at")
    # Old paths go first: a league may now have the path another one had, and paths are checked
    # row by row.
    op.execute("UPDATE public.league_events SET path = NULL")
    op.execute(
        """
        UPDATE public.league_events AS league
        SET name = events.name,
            details = events.details,
            team_size = coalesce(events.team_size || 'v' || events.team_size, league.team_size, ''),
            fee_details = events.fee_details,
            url = events.external_url,
            header_img = events.header_img,
            banner_img = events.banner_img,
            status = coalesce(league.status, 'approved'),
            verified = events.verified,
            game = games.name,
            path = events.path,
            updated_at = events.updated_at,
            seo_title = events.seo_title,
            seo_description = events.seo_description
        FROM public.events
        JOIN public.games ON games.id = events.game_id
        WHERE events.id = league.event_id
        """
    )
    op.execute("ALTER TABLE public.league_events ENABLE TRIGGER trg_league_events_updated_at")


def empty_events_rows() -> None:
    """Back to an id, an owner and a type, for leagues and their parents."""

    op.execute("ALTER TABLE public.events DISABLE TRIGGER trg_events_updated_at")
    op.execute(
        """
        UPDATE public.events
        SET event_type = 'LEAGUE',
            hosting = NULL,
            name = NULL,
            host_profile_id = NULL,
            game_id = NULL,
            path = NULL,
            starts_at = NULL,
            end_date = NULL,
            timezone = NULL,
            team_size = NULL,
            description = '',
            details = '{}',
            external_url = NULL,
            header_img = 'pending',
            banner_img = 'pending',
            seo_title = NULL,
            seo_description = NULL,
            verified = false,
            archived = false,
            cancelled_at = NULL,
            cancel_reason = NULL,
            entry_fee_cents = NULL,
            prize_cents = NULL,
            prize_basis = NULL,
            fee_details = '{}'
        WHERE id IN (
            SELECT event_id FROM public.league_events
            UNION ALL SELECT id FROM public.league_parent_events
        )
        """
    )
    op.execute("ALTER TABLE public.events ENABLE TRIGGER trg_events_updated_at")
