"""Make event_pass_tiers.host_email not null

Revision ID: a5d20c9b7f38
Revises: e7b3f2a86d14
Create Date: 2026-12-06
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a5d20c9b7f38"
down_revision: str | Sequence[str] | None = "e7b3f2a86d14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE public.event_pass_tiers SET host_email = 'contact@usync.gg' WHERE host_email IS NULL"
    )
    op.execute("ALTER TABLE public.event_pass_tiers ALTER COLUMN host_email SET NOT NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE public.event_pass_tiers ALTER COLUMN host_email DROP NOT NULL")
