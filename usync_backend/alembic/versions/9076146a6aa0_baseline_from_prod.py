"""Baseline: prod's schema and reference rows as of 2026-12-05

Revision ID: 9076146a6aa0
Revises:
Create Date: 2026-12-05

Replaces the 84 earlier migrations, which built a schema that didn't match prod
(see docs/adr/backend/backend-0003-alembic-baseline-from-prod.md in the home repo).
Keeps the old head's ID so prod's alembic_version already points here.

Runs, in order:
0. Clear the API roles' grants that a fresh Supabase hands out by default, so
   every object ends up with exactly the grants prod's dump lists. The dump sets
   prod's default privileges itself, at its end.
1. alembic/baseline/<revision>_prod_schema.sql: prod's `public` schema dump,
   including notifications in the supabase_realtime publication.
2. The chat_members_receive policy on realtime.messages (match chat, ADR
   backend-0002), which the dump leaves out with the rest of the realtime schema.
3. alembic/baseline/<revision>_reference_rows.sql: reference rows with prod's IDs.
"""

from pathlib import Path
from typing import Sequence, Union

from alembic import op


revision: str = "9076146a6aa0"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BASELINE_DIR = Path(__file__).resolve().parent.parent / "baseline"

API_ROLES = "anon, authenticated, service_role"
CLEAR_API_ROLE_GRANTS = "\n".join(
    [
        *(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON {kind} FROM {API_ROLES};"
            for kind in ("TABLES", "SEQUENCES", "FUNCTIONS")
        ),
        # Alembic creates alembic_version before this runs, under Supabase's defaults.
        f"REVOKE ALL ON TABLE public.alembic_version FROM {API_ROLES};",
    ]
)

REALTIME_POLICIES = """
CREATE POLICY chat_members_receive ON realtime.messages
    FOR SELECT
    TO authenticated
    USING (
        realtime.messages.extension = 'broadcast'
        AND public.is_open_chat_member((SELECT realtime.topic()))
    );
"""


def _run_sql(sql: str) -> None:
    # Raw DBAPI cursor, no params: nothing parses the dump's ':' or '%'.
    # Same connection, so it runs in Alembic's migration transaction.
    with op.get_bind().connection.cursor() as cursor:
        cursor.execute(sql)


def _run_baseline_file(suffix: str) -> None:
    _run_sql((BASELINE_DIR / f"{revision}_{suffix}.sql").read_text())


def upgrade() -> None:
    _run_sql(CLEAR_API_ROLE_GRANTS)
    _run_baseline_file("prod_schema")
    # The dump sets search_path to '' and other session settings; undo them.
    op.execute("RESET ALL")
    _run_sql(REALTIME_POLICIES)
    _run_baseline_file("reference_rows")


def downgrade() -> None:
    raise NotImplementedError("Cannot downgrade below the baseline (ADR backend-0003).")
