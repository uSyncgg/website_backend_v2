"""Drop the old copies of the facts that are only on events now

Revision ID: c5e0a7b3d9f1
Revises: b7d2f4a91c63
Create Date: 2026-12-17

Home repo spec #168 / ADR 0002: each shared fact exists in one place only. The app stopped reading
and writing these copies with the migrations before this one, so this drops them, with the checks,
unique constraints, indexes and foreign keys on them:

- lan_events and league_events: everything that moved to events, and status. Their updated_at
  triggers go with updated_at. A LAN keeps its venue, coordinates and pass setting, and a league its
  own facts, including a team size that isn't one number, such as "2v2 / 3v3".
- league_parent_events, wager_events and xp_events: status, as listings are published as soon as
  they exist. They keep their other facts, which never moved.
- bracket_events: every copy of its event's facts, and listed_lan_id, which event_id replaced. Its
  venue stays, for events other than LANs.

It stops, changing nothing, and lists the brackets uSync staff built for a listed LAN whose
description isn't on the LAN's event, as nothing else holds it.

Existing tables only lose columns, so the API roles still hold no privileges (ADR 0001) and RLS is
unchanged.

The downgrade adds the columns back as the previous revision had them, optional, and fills them from
events, for listings and brackets created since as well. What it can't restore exactly: a LAN's date
text is in the current wording ("October 30 - November 1, 2026"), as the old free text is gone; every
listing's status is approved; and a hosted LAN's lan_events row has no copies, as before.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5e0a7b3d9f1"
down_revision: str | Sequence[str] | None = "b7d2f4a91c63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Listings that keep their facts in their own table, and only lose their status.
OTHER_LISTINGS = ("league_parent_events", "wager_events", "xp_events")


def upgrade() -> None:
    stop_if_a_description_would_be_lost()
    op.execute("DROP TRIGGER trg_lan_events_updated_at ON public.lan_events")
    op.execute("DROP TRIGGER trg_league_events_updated_at ON public.league_events")
    # listed_lan_id's foreign key, unique constraint and the checks go with their columns too, but
    # naming them makes this fail if they aren't what this expects.
    op.execute(
        """
        ALTER TABLE public.bracket_events
            DROP CONSTRAINT ck_bracket_events_type,
            DROP CONSTRAINT ck_bracket_events_team_size,
            DROP CONSTRAINT ck_bracket_events_cancelled,
            DROP CONSTRAINT bracket_events_listed_lan_id_fkey,
            DROP CONSTRAINT uq_bracket_events_listed_lan_id,
            DROP CONSTRAINT bracket_events_host_profile_id_fkey,
            DROP CONSTRAINT fk_bracket_events_game_id,
            DROP COLUMN name,
            DROP COLUMN event_type,
            DROP COLUMN host_profile_id,
            DROP COLUMN game_id,
            DROP COLUMN team_size,
            DROP COLUMN starts_at,
            DROP COLUMN description,
            DROP COLUMN cancelled_at,
            DROP COLUMN cancel_reason,
            DROP COLUMN listed_lan_id
        """
    )
    op.execute(
        """
        ALTER TABLE public.lan_events
            DROP CONSTRAINT lan_events_path_key,
            DROP COLUMN name,
            DROP COLUMN date,
            DROP COLUMN details,
            DROP COLUMN fee_details,
            DROP COLUMN url,
            DROP COLUMN header_img,
            DROP COLUMN banner_img,
            DROP COLUMN status,
            DROP COLUMN verified,
            DROP COLUMN archived,
            DROP COLUMN game,
            DROP COLUMN path,
            DROP COLUMN updated_at,
            DROP COLUMN seo_title,
            DROP COLUMN seo_description
        """
    )
    op.execute(
        """
        ALTER TABLE public.league_events
            DROP CONSTRAINT uq_league_events_game_path,
            DROP COLUMN name,
            DROP COLUMN details,
            DROP COLUMN fee_details,
            DROP COLUMN url,
            DROP COLUMN header_img,
            DROP COLUMN banner_img,
            DROP COLUMN status,
            DROP COLUMN verified,
            DROP COLUMN game,
            DROP COLUMN path,
            DROP COLUMN updated_at,
            DROP COLUMN seo_title,
            DROP COLUMN seo_description
        """
    )
    for table in OTHER_LISTINGS:
        op.execute(f"ALTER TABLE public.{table} DROP COLUMN status")


def stop_if_a_description_would_be_lost() -> None:
    public_ids = list(
        op.get_bind().scalars(
            sa.text(
                """
                SELECT bracket.public_id
                FROM public.bracket_events AS bracket
                JOIN public.events AS event ON event.id = bracket.event_id
                WHERE event.hosting = 'listed'
                    AND coalesce(bracket.description, '') NOT IN ('', event.description)
                ORDER BY bracket.public_id
                """
            )
        )
    )
    if public_ids:
        raise ValueError(
            "Nothing was changed. These staff-built brackets have a description their listed "
            "LAN's event doesn't. Copy it to the event or clear it first: " + ", ".join(public_ids)
        )


def downgrade() -> None:
    # A default fills every row without an UPDATE, so the updated_at triggers don't fire.
    for table in OTHER_LISTINGS:
        op.execute(
            f"ALTER TABLE public.{table} ADD COLUMN status character varying DEFAULT 'approved'"
        )
        op.execute(f"ALTER TABLE public.{table} ALTER COLUMN status DROP DEFAULT")
    add_lan_copies()
    add_league_copies()
    add_bracket_copies()


def add_lan_copies() -> None:
    op.execute(
        """
        ALTER TABLE public.lan_events
            ADD COLUMN name character varying,
            ADD COLUMN date character varying,
            ADD COLUMN details character varying[],
            ADD COLUMN fee_details character varying[],
            ADD COLUMN url character varying,
            ADD COLUMN header_img character varying,
            ADD COLUMN banner_img character varying,
            ADD COLUMN status character varying,
            ADD COLUMN verified boolean,
            ADD COLUMN archived boolean,
            ADD COLUMN game character varying,
            ADD COLUMN path character varying CONSTRAINT lan_events_path_key UNIQUE,
            ADD COLUMN updated_at timestamp without time zone,
            ADD COLUMN seo_title character varying,
            ADD COLUMN seo_description character varying
        """
    )
    # Hosted LANs' rows only ever had their venue.
    op.execute(
        """
        UPDATE public.lan_events AS lan
        SET name = moved.name,
            date = CASE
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
            status = 'approved',
            verified = moved.verified,
            archived = moved.archived,
            game = coalesce(moved.game, 'Conventions'),
            path = moved.path,
            updated_at = moved.updated_at,
            seo_title = moved.seo_title,
            seo_description = moved.seo_description
        FROM (
            SELECT
                events.*,
                games.name AS game,
                (events.starts_at AT TIME ZONE events.timezone)::date AS first_day
            FROM public.events
            LEFT JOIN public.games ON games.id = events.game_id
            WHERE events.hosting = 'listed'
        ) AS moved
        WHERE moved.id = lan.event_id
        """
    )
    op.execute("ALTER TABLE public.lan_events ALTER COLUMN updated_at SET DEFAULT now()")
    op.execute(
        "CREATE TRIGGER trg_lan_events_updated_at BEFORE UPDATE ON public.lan_events"
        " FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()"
    )


def add_league_copies() -> None:
    op.execute(
        """
        ALTER TABLE public.league_events
            ADD COLUMN name character varying,
            ADD COLUMN details character varying[],
            ADD COLUMN fee_details character varying[],
            ADD COLUMN url character varying,
            ADD COLUMN header_img character varying,
            ADD COLUMN banner_img character varying,
            ADD COLUMN status character varying,
            ADD COLUMN verified boolean,
            ADD COLUMN game character varying,
            ADD COLUMN path character varying,
            ADD COLUMN updated_at timestamp without time zone,
            ADD COLUMN seo_title character varying,
            ADD COLUMN seo_description character varying,
            ADD CONSTRAINT uq_league_events_game_path UNIQUE (game, path)
        """
    )
    op.execute(
        """
        UPDATE public.league_events AS league
        SET name = events.name,
            details = events.details,
            fee_details = events.fee_details,
            url = events.external_url,
            header_img = events.header_img,
            banner_img = events.banner_img,
            status = 'approved',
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
    op.execute("ALTER TABLE public.league_events ALTER COLUMN updated_at SET DEFAULT now()")
    op.execute(
        "CREATE TRIGGER trg_league_events_updated_at BEFORE UPDATE ON public.league_events"
        " FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()"
    )


def add_bracket_copies() -> None:
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ADD COLUMN host_profile_id uuid
                CONSTRAINT bracket_events_host_profile_id_fkey
                REFERENCES public.profiles (id) ON DELETE SET NULL,
            ADD COLUMN name character varying,
            ADD COLUMN event_type character varying,
            ADD COLUMN team_size integer,
            ADD COLUMN starts_at timestamp with time zone,
            ADD COLUMN description character varying DEFAULT '',
            ADD COLUMN game_id smallint
                CONSTRAINT fk_bracket_events_game_id
                REFERENCES public.games (id) ON DELETE RESTRICT,
            ADD COLUMN cancelled_at timestamp with time zone,
            ADD COLUMN cancel_reason text,
            ADD COLUMN listed_lan_id uuid
                CONSTRAINT bracket_events_listed_lan_id_fkey
                REFERENCES public.lan_events (event_id) ON DELETE RESTRICT
                CONSTRAINT uq_bracket_events_listed_lan_id UNIQUE
        """
    )
    # As b7d2f4a91c63's downgrade: a listed LAN can be cancelled on its own, with no reason, and
    # then its bracket isn't.
    op.execute(
        """
        UPDATE public.bracket_events AS bracket
        SET name = event.name,
            event_type = event.event_type,
            host_profile_id = event.host_profile_id,
            game_id = event.game_id,
            team_size = event.team_size,
            starts_at = event.starts_at,
            description = event.description,
            cancelled_at = CASE WHEN event.cancel_reason IS NOT NULL THEN event.cancelled_at END,
            cancel_reason = event.cancel_reason,
            listed_lan_id = CASE WHEN event.hosting = 'listed' THEN event.id END
        FROM public.events AS event
        WHERE event.id = bracket.event_id
        """
    )
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ADD CONSTRAINT ck_bracket_events_cancelled CHECK (
                (cancelled_at IS NULL) = (cancel_reason IS NULL)
                AND (cancel_reason IS NULL OR cancel_reason IN ('host', 'min_entrants', 'admin'))
            ),
            ADD CONSTRAINT ck_bracket_events_team_size CHECK (team_size >= 1 AND team_size <= 10),
            -- As the baseline wrote it.
            ADD CONSTRAINT ck_bracket_events_type CHECK (
                (event_type)::text = ANY (
                    (ARRAY['league'::character varying, 'lan'::character varying,
                    'tournament'::character varying])::text[]
                )
            )
        """
    )
    op.execute("CREATE INDEX ix_bracket_events_game_id ON public.bracket_events (game_id)")
    op.execute(
        "CREATE INDEX ix_bracket_events_host_profile_id ON public.bracket_events (host_profile_id)"
    )
