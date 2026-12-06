"""Grant authenticated SELECT on notifications so Realtime delivers them

Revision ID: e7b3f2a86d14
Revises: c4a1d7e09b52
Create Date: 2026-12-06

On the allowlist in docs/adr/0001-api-roles-have-no-data-access.md in the home repo.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "e7b3f2a86d14"
down_revision: Union[str, Sequence[str], None] = "c4a1d7e09b52"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Realtime rejects a Postgres Changes subscription, silently for the client, without SELECT.
    # The notifications_select_own policy still limits each account to its own rows.
    op.execute("GRANT SELECT ON public.notifications TO authenticated")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON public.notifications FROM authenticated")
