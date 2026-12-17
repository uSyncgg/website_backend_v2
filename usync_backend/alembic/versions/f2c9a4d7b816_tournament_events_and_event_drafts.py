"""Add tables for listed tournaments' match settings and hosts' draft events

Revision ID: f2c9a4d7b816
Revises: d41f6b8c2e07
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002. Nothing uses either table yet: they're for #169.

tournament_events belongs to listed tournaments only. Its event_type and hosting columns always say
so, and its foreign key matches them with the event's own, so the database also refuses to change
the type or hosting of an event that still has a row here. Converting one to hosted (#171) deletes
its row first, in the same transaction.

event_drafts holds unfinished events. A draft event's id becomes its event's id when it's published.
Deleting an account deletes its draft events, unlike its events, which only lose their owner.

Both tables get RLS and no policies. c4a1d7e09b52 already stopped new tables from giving the API
roles any privileges (ADR 0001).

The downgrade removes both tables, with any match settings and draft events in them.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f2c9a4d7b816"
down_revision: str | Sequence[str] | None = "d41f6b8c2e07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # id is already unique: this is only what tournament_events' foreign key has to point at.
    op.execute(
        "ALTER TABLE public.events"
        " ADD CONSTRAINT uq_events_id_event_type_hosting UNIQUE (id, event_type, hosting)"
    )
    op.execute(
        """
        CREATE TABLE public.tournament_events (
            event_id uuid CONSTRAINT tournament_events_pkey PRIMARY KEY,
            event_type character varying NOT NULL GENERATED ALWAYS AS ('tournament') STORED,
            hosting text NOT NULL GENERATED ALWAYS AS ('listed') STORED,
            best_of integer NOT NULL,
            game_title_id integer
                CONSTRAINT tournament_events_game_title_id_fkey
                REFERENCES public.game_titles (id) ON DELETE RESTRICT,
            game_mode_id integer
                CONSTRAINT tournament_events_game_mode_id_fkey
                REFERENCES public.game_modes (id) ON DELETE RESTRICT,
            regions text[] NOT NULL,
            platform text NOT NULL DEFAULT 'pc_allowed',
            skills text[] NOT NULL,
            CONSTRAINT tournament_events_listed_tournament_fkey
                FOREIGN KEY (event_id, event_type, hosting)
                REFERENCES public.events (id, event_type, hosting) ON DELETE CASCADE,
            CONSTRAINT ck_tournament_events_best_of CHECK (best_of BETWEEN 1 AND 9 AND best_of % 2 = 1),
            CONSTRAINT ck_tournament_events_platform CHECK (platform IN ('pc_allowed', 'console_only')),
            CONSTRAINT ck_tournament_events_regions CHECK (
                regions <@ ARRAY['ALL', 'NA', 'USA', 'EU', 'UK', 'APAC', 'OCE', 'SA', 'ME']
                AND cardinality(regions) > 0
                AND ('ALL' <> ALL (regions) OR cardinality(regions) = 1)
            ),
            CONSTRAINT ck_tournament_events_skills CHECK (
                cardinality(skills) > 0
                AND array_position(skills, NULL) IS NULL
                AND '' <> ALL (skills)
            )
        )
        """
    )
    op.execute("ALTER TABLE public.tournament_events ENABLE ROW LEVEL SECURITY")

    op.execute(
        """
        CREATE TABLE public.event_drafts (
            id uuid CONSTRAINT event_drafts_pkey PRIMARY KEY,
            user_id uuid NOT NULL
                CONSTRAINT event_drafts_user_id_fkey
                REFERENCES public.users (id) ON DELETE CASCADE,
            form jsonb NOT NULL,
            created_at timestamp with time zone NOT NULL DEFAULT now(),
            updated_at timestamp with time zone NOT NULL DEFAULT now(),
            CONSTRAINT ck_event_drafts_form CHECK (jsonb_typeof(form) = 'object')
        )
        """
    )
    op.execute("CREATE INDEX ix_event_drafts_user_id ON public.event_drafts (user_id)")
    op.execute(
        "CREATE TRIGGER trg_event_drafts_updated_at BEFORE UPDATE ON public.event_drafts"
        " FOR EACH ROW EXECUTE FUNCTION public.set_updated_at()"
    )
    op.execute("ALTER TABLE public.event_drafts ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DROP TABLE public.event_drafts")
    op.execute("DROP TABLE public.tournament_events")
    op.execute("ALTER TABLE public.events DROP CONSTRAINT uq_events_id_event_type_hosting")
