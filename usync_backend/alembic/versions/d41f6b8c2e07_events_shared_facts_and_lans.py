"""Keep what every event shares on events, and move listed LANs' shared facts there

Revision ID: d41f6b8c2e07
Revises: b81c4e2f9d63
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002: events becomes the one identity of every event, and holds the facts
listed and hosted events share. This adds those columns and the rules on them, then moves the listed
LANs over. The rules on an event's facts only apply once it has a hosting, so events rows that
haven't moved yet (leagues) and those that never will (listed platforms, league parents) keep
working with nothing but an id and a type.

A LAN's date was free text. Its first day, last day and timezone come from d41f6b8c2e07_lan_dates.csv,
which uSync staff review; it starts at noon at the venue. LANs marked cancelled there get this
migration's time, as the real one isn't known, and no reason. lan_events keeps its old columns until
a later migration drops them, but they're optional, as nothing writes them any more.

It stops, changing nothing, and lists the events it can't convert. Entries in the dates file for
LANs that aren't in the database are ignored, so an empty database migrates too.

New columns on an existing table, so the API roles still hold no privileges (ADR 0001) and RLS is
unchanged.

The downgrade copies the facts back. What it can't restore exactly: a LAN whose dates changed since,
or that was listed since, gets its date text in the new wording; every LAN's event type becomes LAN;
missing coordinates become 0, 0; and cancellations are lost, as lan_events has nowhere to keep them.
"""

import csv
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

revision: str = "d41f6b8c2e07"
down_revision: str | Sequence[str] | None = "b81c4e2f9d63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LAN_DATES_FILE = Path(__file__).with_name(f"{revision}_lan_dates.csv")

# What stops the migration, and a query for the ids of the events it's true of.
STOPS = {
    "LANs that are still pending": "SELECT event_id FROM public.lan_events WHERE status = 'pending'",
    f"LANs missing from {LAN_DATES_FILE.name}": """
        SELECT event_id FROM public.lan_events
        WHERE event_id NOT IN (SELECT event_id FROM lan_dates)
    """,
    "LANs whose game isn't in games or Conventions": """
        SELECT event_id FROM public.lan_events
        WHERE game <> 'Conventions' AND game NOT IN (SELECT name FROM public.games)
    """,
    "LANs whose path is reserved or has no leading slash": """
        SELECT event_id FROM public.lan_events
        WHERE path NOT LIKE '/_%' OR lower(btrim(path, '/')) IN ('all', 'call-of-duty-tournaments')
    """,
    "LANs with no name or external URL": """
        SELECT event_id FROM public.lan_events WHERE btrim(name) = '' OR btrim(url) = ''
    """,
    "events rows with no listing": """
        SELECT id FROM public.events
        WHERE id NOT IN (
            SELECT event_id FROM public.lan_events
            UNION ALL SELECT event_id FROM public.league_events
            UNION ALL SELECT id FROM public.league_parent_events
            UNION ALL SELECT event_id FROM public.wager_events
            UNION ALL SELECT event_id FROM public.xp_events
        )
    """,
}


def upgrade() -> None:
    load_lan_dates()
    stop_if_anything_cant_be_converted()
    add_shared_columns()
    make_old_lan_columns_optional()
    move_lans()
    add_rules()
    # Only now, or it would replace the updated_at values that were just copied.
    op.execute(
        "CREATE TRIGGER trg_events_updated_at BEFORE UPDATE ON public.events"
        " FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()"
    )
    op.execute("DROP TABLE lan_dates")


def load_lan_dates() -> None:
    """Puts the reviewed list in a temporary table, lan_dates."""

    op.execute(
        """
        CREATE TEMPORARY TABLE lan_dates (
            event_id uuid PRIMARY KEY,
            start_date date NOT NULL,
            end_date date NOT NULL,
            timezone text NOT NULL,
            cancelled boolean NOT NULL
        )
        """
    )
    reviewed: dict[str, dict[str, object]] = {}
    with LAN_DATES_FILE.open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            event_id = row["event_id"].lower()
            if event_id in reviewed:
                raise ValueError(f"{LAN_DATES_FILE.name} has {event_id} twice. Nothing was changed.")
            try:
                reviewed[event_id] = reviewed_dates(row)
            except (KeyError, ValueError) as error:
                raise ValueError(
                    f"{LAN_DATES_FILE.name} has a mistake for {event_id}: {error}. Nothing was changed."
                ) from error
    if reviewed:
        op.get_bind().execute(
            sa.text(
                "INSERT INTO lan_dates VALUES (:event_id, :start_date, :end_date, :timezone, :cancelled)"
            ),
            list(reviewed.values()),
        )


def reviewed_dates(row: dict[str, str]) -> dict[str, object]:
    start_date = date.fromisoformat(row["start_date"])
    end_date = date.fromisoformat(row["end_date"])
    if end_date < start_date:
        raise ValueError("it ends before it starts")
    ZoneInfo(row["timezone"])
    if row["cancelled"] not in ("", "yes"):
        raise ValueError(f"cancelled is {row['cancelled']!r}, not yes or empty")
    return {
        "event_id": row["event_id"],
        "start_date": start_date,
        "end_date": end_date,
        "timezone": row["timezone"],
        "cancelled": row["cancelled"] == "yes",
    }


def stop_if_anything_cant_be_converted() -> None:
    problems = []
    for problem, query in STOPS.items():
        event_ids = sorted(str(event_id) for event_id in op.get_bind().scalars(sa.text(query)))
        if event_ids:
            problems.append(f"{problem}: {', '.join(event_ids)}")
    if problems:
        raise ValueError("Nothing was changed. Fix these first:\n- " + "\n- ".join(problems))


def add_shared_columns() -> None:
    # updated_at has no timezone, like the listing tables': the API sends it as stored.
    op.execute(
        """
        ALTER TABLE public.events
            ADD COLUMN hosting text,
            ADD COLUMN name text,
            ADD COLUMN host_profile_id uuid
                CONSTRAINT events_host_profile_id_fkey
                REFERENCES public.profiles (id) ON DELETE SET NULL,
            ADD COLUMN game_id smallint
                CONSTRAINT events_game_id_fkey REFERENCES public.games (id) ON DELETE RESTRICT,
            ADD COLUMN path text,
            ADD COLUMN starts_at timestamp with time zone,
            ADD COLUMN end_date date,
            ADD COLUMN timezone text,
            ADD COLUMN team_size integer,
            ADD COLUMN description text NOT NULL DEFAULT '',
            ADD COLUMN details text[] NOT NULL DEFAULT '{}',
            ADD COLUMN external_url text,
            ADD COLUMN header_img text NOT NULL DEFAULT 'pending',
            ADD COLUMN banner_img text NOT NULL DEFAULT 'pending',
            ADD COLUMN seo_title text,
            ADD COLUMN seo_description text,
            ADD COLUMN verified boolean NOT NULL DEFAULT false,
            ADD COLUMN archived boolean NOT NULL DEFAULT false,
            ADD COLUMN cancelled_at timestamp with time zone,
            ADD COLUMN cancel_reason text,
            ADD COLUMN entry_fee_cents integer,
            ADD COLUMN prize_cents integer,
            ADD COLUMN prize_basis text,
            ADD COLUMN fee_details text[] NOT NULL DEFAULT '{}',
            ADD COLUMN updated_at timestamp without time zone NOT NULL DEFAULT now()
        """
    )


def make_old_lan_columns_optional() -> None:
    op.execute(
        """
        ALTER TABLE public.lan_events
            ALTER COLUMN name DROP NOT NULL,
            ALTER COLUMN date DROP NOT NULL,
            ALTER COLUMN details DROP NOT NULL,
            ALTER COLUMN fee_details DROP NOT NULL,
            ALTER COLUMN url DROP NOT NULL,
            ALTER COLUMN header_img DROP NOT NULL,
            ALTER COLUMN banner_img DROP NOT NULL,
            ALTER COLUMN status DROP NOT NULL,
            ALTER COLUMN verified DROP NOT NULL,
            ALTER COLUMN archived DROP NOT NULL,
            ALTER COLUMN game DROP NOT NULL,
            ALTER COLUMN path DROP NOT NULL,
            ALTER COLUMN updated_at DROP NOT NULL,
            ALTER COLUMN lat DROP NOT NULL,
            ALTER COLUMN lat DROP DEFAULT,
            ALTER COLUMN long DROP NOT NULL,
            ALTER COLUMN long DROP DEFAULT
        """
    )


def move_lans() -> None:
    op.execute(
        """
        UPDATE public.events
        SET event_type = 'lan',
            hosting = 'listed',
            name = lan.name,
            game_id = games.id,
            path = lan.path,
            starts_at = (dates.start_date + time '12:00') AT TIME ZONE dates.timezone,
            end_date = dates.end_date,
            timezone = dates.timezone,
            details = lan.details,
            external_url = lan.url,
            header_img = lan.header_img,
            banner_img = lan.banner_img,
            seo_title = lan.seo_title,
            seo_description = lan.seo_description,
            verified = lan.verified,
            archived = lan.archived,
            cancelled_at = CASE WHEN dates.cancelled THEN now() END,
            fee_details = lan.fee_details,
            updated_at = lan.updated_at
        FROM public.lan_events AS lan
        JOIN lan_dates AS dates ON dates.event_id = lan.event_id
        LEFT JOIN public.games ON games.name = lan.game
        WHERE events.id = lan.event_id
        """
    )


def add_rules() -> None:
    # A check passes when it comes out null, so each one says what a missing value means.
    op.execute(
        """
        ALTER TABLE public.events
            ADD CONSTRAINT ck_events_hosting CHECK (
                (event_type IN ('league', 'lan', 'tournament')) = (hosting IS NOT NULL)
                AND (hosting IS NULL OR hosting IN ('listed', 'hosted'))
            ),
            ADD CONSTRAINT ck_events_name CHECK (hosting IS NULL OR coalesce(btrim(name), '') <> ''),
            ADD CONSTRAINT ck_events_path CHECK (
                hosting IS NULL
                OR (
                    path IS NOT NULL
                    AND path LIKE '/_%'
                    AND lower(btrim(path, '/')) NOT IN ('all', 'call-of-duty-tournaments')
                )
            ),
            ADD CONSTRAINT ck_events_game CHECK (
                hosting IS NULL OR game_id IS NOT NULL OR (event_type = 'lan' AND hosting = 'listed')
            ),
            ADD CONSTRAINT ck_events_external_url CHECK (
                hosting IS NULL
                OR (hosting = 'listed' AND coalesce(btrim(external_url), '') <> '')
                OR (hosting = 'hosted' AND external_url IS NULL)
            ),
            ADD CONSTRAINT ck_events_dates CHECK (
                hosting IS NULL
                OR (
                    (starts_at IS NOT NULL OR (event_type = 'league' AND hosting = 'listed'))
                    AND (
                        event_type <> 'lan'
                        OR hosting = 'hosted'
                        OR (end_date IS NOT NULL AND timezone IS NOT NULL)
                    )
                )
            ),
            ADD CONSTRAINT ck_events_end_date CHECK (
                starts_at IS NULL
                OR end_date IS NULL
                OR (timezone IS NOT NULL AND end_date >= (starts_at AT TIME ZONE timezone)::date)
            ),
            ADD CONSTRAINT ck_events_team_size CHECK (
                (team_size IS NULL OR team_size BETWEEN 1 AND 10)
                AND (hosting IS DISTINCT FROM 'hosted' OR team_size IS NOT NULL)
            ),
            ADD CONSTRAINT ck_events_cancelled CHECK (
                (cancel_reason IS NULL OR cancel_reason IN ('host', 'min_entrants', 'admin'))
                AND (cancel_reason IS NULL OR cancelled_at IS NOT NULL)
                AND (
                    hosting IS DISTINCT FROM 'hosted'
                    OR (cancelled_at IS NULL) = (cancel_reason IS NULL)
                )
            ),
            ADD CONSTRAINT ck_events_listed_money CHECK (
                (entry_fee_cents IS NULL OR entry_fee_cents >= 0)
                AND (prize_cents IS NULL OR prize_cents >= 0)
                AND (prize_cents IS NULL) = (prize_basis IS NULL)
                AND (prize_basis IS NULL OR prize_basis IN ('guaranteed', 'entrant_based'))
                AND (
                    hosting IS DISTINCT FROM 'hosted'
                    OR (entry_fee_cents IS NULL AND prize_cents IS NULL AND fee_details = '{}')
                )
            )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_events_lan_path ON public.events (path) WHERE event_type = 'lan'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_events_tournament_path ON public.events (path)"
        " WHERE event_type = 'tournament'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_events_league_game_path ON public.events (game_id, path)"
        " WHERE event_type = 'league'"
    )
    op.execute("CREATE INDEX ix_events_game_id ON public.events (game_id)")
    op.execute("CREATE INDEX ix_events_host_profile_id ON public.events (host_profile_id)")


def downgrade() -> None:
    load_lan_dates()
    copy_lans_back()
    op.execute("DROP TABLE lan_dates")
    op.execute(
        """
        ALTER TABLE public.lan_events
            ALTER COLUMN name SET NOT NULL,
            ALTER COLUMN date SET NOT NULL,
            ALTER COLUMN details SET NOT NULL,
            ALTER COLUMN fee_details SET NOT NULL,
            ALTER COLUMN url SET NOT NULL,
            ALTER COLUMN header_img SET NOT NULL,
            ALTER COLUMN banner_img SET NOT NULL,
            ALTER COLUMN status SET NOT NULL,
            ALTER COLUMN verified SET NOT NULL,
            ALTER COLUMN archived SET NOT NULL,
            ALTER COLUMN game SET NOT NULL,
            ALTER COLUMN path SET NOT NULL,
            ALTER COLUMN updated_at SET NOT NULL,
            ALTER COLUMN lat SET DEFAULT 0.0,
            ALTER COLUMN lat SET NOT NULL,
            ALTER COLUMN long SET DEFAULT 0.0,
            ALTER COLUMN long SET NOT NULL
        """
    )
    op.execute("DROP TRIGGER trg_events_updated_at ON public.events")
    # Their checks and indexes go with them.
    op.execute(
        """
        ALTER TABLE public.events
            DROP COLUMN hosting,
            DROP COLUMN name,
            DROP COLUMN host_profile_id,
            DROP COLUMN game_id,
            DROP COLUMN path,
            DROP COLUMN starts_at,
            DROP COLUMN end_date,
            DROP COLUMN timezone,
            DROP COLUMN team_size,
            DROP COLUMN description,
            DROP COLUMN details,
            DROP COLUMN external_url,
            DROP COLUMN header_img,
            DROP COLUMN banner_img,
            DROP COLUMN seo_title,
            DROP COLUMN seo_description,
            DROP COLUMN verified,
            DROP COLUMN archived,
            DROP COLUMN cancelled_at,
            DROP COLUMN cancel_reason,
            DROP COLUMN entry_fee_cents,
            DROP COLUMN prize_cents,
            DROP COLUMN prize_basis,
            DROP COLUMN fee_details,
            DROP COLUMN updated_at
        """
    )
    op.execute("UPDATE public.events SET event_type = 'LAN' WHERE event_type = 'lan'")


def copy_lans_back() -> None:
    # Off, or it would replace the updated_at values being copied.
    op.execute("ALTER TABLE public.lan_events DISABLE TRIGGER trg_lan_events_updated_at")
    # Old paths go first: a LAN may now have the path another one had, and paths are checked row by
    # row.
    op.execute("UPDATE public.lan_events SET path = NULL")
    op.execute(
        """
        UPDATE public.lan_events AS lan
        SET name = moved.name,
            date = CASE
                WHEN lan.date IS NOT NULL AND moved.dates_unchanged THEN lan.date
                WHEN moved.first_day = moved.end_date THEN to_char(moved.first_day, 'FMMonth FMDD, YYYY')
                WHEN date_trunc('month', moved.first_day) = date_trunc('month', moved.end_date)
                    THEN to_char(moved.first_day, 'FMMonth FMDD') || to_char(moved.end_date, ' - FMDD, YYYY')
                WHEN date_trunc('year', moved.first_day) = date_trunc('year', moved.end_date)
                    THEN to_char(moved.first_day, 'FMMonth FMDD') || to_char(moved.end_date, ' - FMMonth FMDD, YYYY')
                ELSE to_char(moved.first_day, 'FMMonth FMDD, YYYY') || to_char(moved.end_date, ' - FMMonth FMDD, YYYY')
            END,
            details = moved.details,
            fee_details = moved.fee_details,
            url = moved.external_url,
            header_img = moved.header_img,
            banner_img = moved.banner_img,
            status = coalesce(lan.status, 'approved'),
            verified = moved.verified,
            archived = moved.archived,
            game = coalesce(moved.game, 'Conventions'),
            path = moved.path,
            lat = coalesce(lan.lat, 0.0),
            long = coalesce(lan.long, 0.0),
            updated_at = moved.updated_at,
            seo_title = moved.seo_title,
            seo_description = moved.seo_description
        FROM (
            SELECT
                events.*,
                games.name AS game,
                (events.starts_at AT TIME ZONE events.timezone)::date AS first_day,
                coalesce(
                    dates.start_date = (events.starts_at AT TIME ZONE events.timezone)::date
                        AND dates.end_date = events.end_date,
                    false
                ) AS dates_unchanged
            FROM public.events
            LEFT JOIN public.games ON games.id = events.game_id
            LEFT JOIN lan_dates AS dates ON dates.event_id = events.id
        ) AS moved
        WHERE moved.id = lan.event_id
        """
    )
    op.execute("ALTER TABLE public.lan_events ENABLE TRIGGER trg_lan_events_updated_at")
