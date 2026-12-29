"""Add the row every server shares to space out address lookups

Revision ID: a9d3c6e1f748
Revises: c5e0a7b3d9f1
Create Date: 2026-12-29

Home repo spec #172, ticket #286. Nominatim allows 1 request a second from all of uSync, so the
servers and the sweeper take turns through this table's only row. The app creates the row on first
use, so nothing is seeded.

The sweeper_ columns are for the job that looks up cities entered by hand (#288): when it may next
look one up, and how many of its tries in a row have failed.

RLS is on with no policies. c4a1d7e09b52 already stopped new tables from giving the API roles any
privileges (ADR 0001).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a9d3c6e1f748"
down_revision: str | Sequence[str] | None = "c5e0a7b3d9f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE public.address_lookup_schedule (
            id smallint NOT NULL DEFAULT 1 CONSTRAINT address_lookup_schedule_pkey PRIMARY KEY,
            next_request_at timestamp with time zone NOT NULL DEFAULT now(),
            sweeper_next_try_at timestamp with time zone,
            sweeper_failures integer NOT NULL DEFAULT 0,
            CONSTRAINT ck_address_lookup_schedule_one_row CHECK (id = 1),
            CONSTRAINT ck_address_lookup_schedule_sweeper_failures CHECK (sweeper_failures >= 0)
        )
        """
    )
    op.execute("ALTER TABLE public.address_lookup_schedule ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DROP TABLE public.address_lookup_schedule")
