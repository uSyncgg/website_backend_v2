"""Index hosted events by game, type and start time, for the game pages

Revision ID: a6f4c0d92e58
Revises: b3d8e1f47a92
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002: discover now filters and sorts on `events`. The index leaves out what
it never lists, listed and cancelled events. Equal start times are then sorted by bracket id, which
isn't on `events`.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a6f4c0d92e58"
down_revision: str | Sequence[str] | None = "b3d8e1f47a92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX ix_events_discover ON public.events (game_id, event_type, starts_at)
        WHERE hosting = 'hosted' AND cancel_reason IS NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX public.ix_events_discover")
