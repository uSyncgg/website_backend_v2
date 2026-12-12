"""Add the Groups + Double Elimination format for listed LAN brackets, with its group stage

Revision ID: 6a90a9080011
Revises: 716d25ebfaf7
Create Date: 2026-12-12

Home repo spec #159: a listed LAN bracket can play a group stage (each group a round robin) before
a double elimination bracket. Group matches get their own stage, the event keeps its group count
and group-stage best of next to best_of / final_best_of, and listed_only keeps the format off the
hosts' list while listed and hosted brackets are being merged. Columns, a check and a reference row
only, so the API roles still hold no privileges (ADR 0001) and RLS is unchanged.

Downgrading fails while any bracket uses the format or has a group match: those rows would lose
their meaning, so they have to be removed on purpose first.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "6a90a9080011"
down_revision: str | Sequence[str] | None = "716d25ebfaf7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.bracket_matches
            DROP CONSTRAINT ck_bracket_matches_stage,
            ADD CONSTRAINT ck_bracket_matches_stage
                CHECK (stage IN ('main', 'winners', 'losers', 'grand', 'group'))
        """
    )
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ADD COLUMN group_count smallint,
            ADD COLUMN group_best_of smallint,
            ADD CONSTRAINT ck_bracket_events_group_stage CHECK (
                (group_count IS NULL) = (group_best_of IS NULL)
                AND (group_count IS NULL OR group_count >= 2)
                AND (group_best_of IS NULL OR (group_best_of BETWEEN 1 AND 9 AND group_best_of % 2 = 1))
            )
        """
    )
    op.execute(
        "ALTER TABLE public.bracket_formats ADD COLUMN listed_only boolean NOT NULL DEFAULT false"
    )
    op.execute(
        """
        INSERT INTO public.bracket_formats
            (key, label, description, has_final, min_entrants, enabled, sort_order, listed_only)
        VALUES (
            'groups_double_elim',
            'Groups + Double Elimination',
            'A group stage where everyone plays their group once, then a double elimination bracket.',
            true,
            6,
            true,
            5,
            true
        )
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM public.bracket_formats WHERE key = 'groups_double_elim'")
    op.execute("ALTER TABLE public.bracket_formats DROP COLUMN listed_only")
    op.execute(
        """
        ALTER TABLE public.bracket_events
            DROP CONSTRAINT ck_bracket_events_group_stage,
            DROP COLUMN group_best_of,
            DROP COLUMN group_count
        """
    )
    op.execute(
        """
        ALTER TABLE public.bracket_matches
            DROP CONSTRAINT ck_bracket_matches_stage,
            ADD CONSTRAINT ck_bracket_matches_stage
                CHECK (stage IN ('main', 'winners', 'losers', 'grand'))
        """
    )
