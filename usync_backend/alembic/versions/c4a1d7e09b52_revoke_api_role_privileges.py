"""Revoke leftover API-role privileges; enable RLS on tournaments_parent

Revision ID: c4a1d7e09b52
Revises: 9076146a6aa0
Create Date: 2026-12-06

Implements docs/adr/0001-api-roles-have-no-data-access.md in the home repo.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "c4a1d7e09b52"
down_revision: Union[str, Sequence[str], None] = "9076146a6aa0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PRIVILEGES = "REFERENCES, TRIGGER, TRUNCATE, MAINTAIN"
API_ROLES = "anon, authenticated"


def upgrade() -> None:
    op.execute("ALTER TABLE public.tournaments_parent ENABLE ROW LEVEL SECURITY")

    op.execute(f"REVOKE {PRIVILEGES} ON ALL TABLES IN SCHEMA public FROM {API_ROLES}")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE {PRIVILEGES} ON TABLES FROM {API_ROLES}"
    )

    op.execute("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
    # No IN SCHEMA: PUBLIC's EXECUTE is a built-in default, which a per-schema revoke can't remove.
    op.execute("ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")


def downgrade() -> None:
    op.execute("ALTER DEFAULT PRIVILEGES FOR ROLE postgres GRANT EXECUTE ON FUNCTIONS TO PUBLIC")
    op.execute("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO PUBLIC")
    # The baseline keeps these closed to PUBLIC and to the API roles.
    op.execute("REVOKE EXECUTE ON FUNCTION public.is_open_chat_member(text) FROM PUBLIC")

    op.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT {PRIVILEGES} ON TABLES TO {API_ROLES}"
    )
    op.execute(f"GRANT {PRIVILEGES} ON ALL TABLES IN SCHEMA public TO {API_ROLES}")
    op.execute(f"REVOKE {PRIVILEGES} ON public.admins, public.admin_audit_log FROM {API_ROLES}")

    op.execute("ALTER TABLE public.tournaments_parent DISABLE ROW LEVEL SECURITY")
