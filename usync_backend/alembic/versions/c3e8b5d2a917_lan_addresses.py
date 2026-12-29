"""Add a LAN's typed address, matched address and pin state to lan_events

Revision ID: c3e8b5d2a917
Revises: a9d3c6e1f748
Create Date: 2026-12-29

Home repo spec #172, tickets #287 and #288. Existing LANs keep all three empty: nothing looks
them up, and they read as they did.

A pin is 'exact' on the building or venue the host picked, 'approximate_match' on the street,
postcode or city they picked, and 'city' on the city they entered by hand, once the sweeper has
looked it up. Until then it's 'waiting', and 'city_not_found' if there's no such city.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3e8b5d2a917"
down_revision: str | Sequence[str] | None = "a9d3c6e1f748"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.lan_events
            ADD COLUMN typed_address text,
            ADD COLUMN matched_address text,
            ADD COLUMN pin_state text,
            ADD CONSTRAINT ck_lan_events_pin_state CHECK (
                pin_state IS NULL
                OR pin_state IN (
                    'exact', 'approximate_match', 'city', 'waiting', 'city_not_found'
                )
            ),
            ADD CONSTRAINT ck_lan_events_address CHECK (
                (typed_address IS NULL) = (pin_state IS NULL)
                AND (matched_address IS NOT NULL)
                    = coalesce(pin_state IN ('exact', 'approximate_match'), false)
            ),
            ADD CONSTRAINT ck_lan_events_pin CHECK (
                pin_state IS NULL
                OR (pin_state IN ('exact', 'approximate_match', 'city'))
                    = (lat IS NOT NULL AND long IS NOT NULL)
            )
        """
    )


def downgrade() -> None:
    # Dropping a column drops the checks that use it.
    op.execute(
        """
        ALTER TABLE public.lan_events
            DROP COLUMN typed_address,
            DROP COLUMN matched_address,
            DROP COLUMN pin_state
        """
    )
