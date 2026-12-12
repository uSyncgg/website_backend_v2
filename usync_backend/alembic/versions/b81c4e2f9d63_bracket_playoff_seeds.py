"""Store a group stage's confirmed playoff seeding in bracket_playoff_seeds

Revision ID: b81c4e2f9d63
Revises: 6a90a9080011
Create Date: 2026-12-12

Home repo spec #159 / ADR backend-0005: once every group match of a Groups + Double Elimination
bracket is played, staff confirm the winners-bracket and losers-bracket seed lists, and the engine
builds the double elimination bracket from them from then on. An entry appears once per bracket
(primary key), each seed once per side, and the rows go with the bracket. An entry with a playoff
seed can't be deleted on its own: that would silently change a built playoff bracket, so the seeding
must be reset first. NO ACTION, checked at commit, not RESTRICT: RESTRICT also refuses deleting the
event, whose cascade reaches its entries before its brackets' seeds. RLS on and no grants: the API roles reach nothing (ADR 0001; default
privileges are already revoked).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b81c4e2f9d63"
down_revision: str | Sequence[str] | None = "6a90a9080011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE public.bracket_playoff_seeds (
            bracket_id uuid NOT NULL
                REFERENCES public.brackets(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
            entry_id uuid NOT NULL
                REFERENCES public.bracket_entries(id) ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
            side text NOT NULL,
            seed smallint NOT NULL,
            CONSTRAINT bracket_playoff_seeds_pkey PRIMARY KEY (bracket_id, entry_id),
            CONSTRAINT uq_bracket_playoff_seeds_side_seed UNIQUE (bracket_id, side, seed),
            CONSTRAINT ck_bracket_playoff_seeds_side CHECK (side IN ('winners', 'losers')),
            CONSTRAINT ck_bracket_playoff_seeds_seed CHECK (seed >= 1)
        )
        """
    )
    op.execute("CREATE INDEX ix_bracket_playoff_seeds_entry ON public.bracket_playoff_seeds (entry_id)")
    op.execute("ALTER TABLE public.bracket_playoff_seeds ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DROP TABLE public.bracket_playoff_seeds")
