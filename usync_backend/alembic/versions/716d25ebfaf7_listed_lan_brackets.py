"""Let a hosted event hold the bracket of a listed LAN's main event, with team-less entrants

Revision ID: 716d25ebfaf7
Revises: a5d20c9b7f38
Create Date: 2026-12-09

Temporary design (home repo spec #148): uSync staff build the bracket of a listed LAN's main
event on a hidden hosted event linked to the LAN. Its entrants come from paid pass orders or are
added by hand; they have no uSync team or profile. New columns on existing tables only, so the
API roles still hold no privileges (ADR 0001) and RLS is unchanged.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "716d25ebfaf7"
down_revision: str | Sequence[str] | None = "a5d20c9b7f38"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ADD COLUMN listed_lan_id uuid
                CONSTRAINT bracket_events_listed_lan_id_fkey
                REFERENCES public.lan_events (event_id) ON DELETE RESTRICT,
            ADD CONSTRAINT uq_bracket_events_listed_lan_id UNIQUE (listed_lan_id)
        """
    )
    op.execute(
        """
        ALTER TABLE public.bracket_entries
            ADD COLUMN source text,
            ADD COLUMN gamertags jsonb NOT NULL DEFAULT '[]'::jsonb,
            ADD COLUMN pass_order_id uuid
                CONSTRAINT bracket_entries_pass_order_id_fkey
                REFERENCES public.event_registrations (id) ON DELETE SET NULL,
            ADD COLUMN excluded boolean NOT NULL DEFAULT false,
            ADD CONSTRAINT ck_bracket_entries_source
                CHECK (source IS NULL OR source IN ('pass_order', 'hand_added')),
            ADD CONSTRAINT ck_bracket_entries_gamertags CHECK (jsonb_typeof(gamertags) = 'array'),
            ADD CONSTRAINT ck_bracket_entries_pass_order
                CHECK (pass_order_id IS NULL OR source = 'pass_order'),
            ADD CONSTRAINT ck_bracket_entries_excluded CHECK (NOT excluded OR source = 'pass_order'),
            ADD CONSTRAINT uq_bracket_entries_pass_order_id UNIQUE (pass_order_id)
        """
    )
    # Hosted entries are left out: team names are only unique per owner, so two hosted teams can
    # already share a name in one event.
    op.execute(
        "CREATE UNIQUE INDEX uq_bracket_entries_listed_name"
        " ON public.bracket_entries (event_id, lower(name)) WHERE source IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX public.uq_bracket_entries_listed_name")
    op.execute(
        """
        ALTER TABLE public.bracket_entries
            DROP COLUMN excluded,
            DROP COLUMN pass_order_id,
            DROP COLUMN gamertags,
            DROP COLUMN source
        """
    )
    op.execute("ALTER TABLE public.bracket_events DROP COLUMN listed_lan_id")
