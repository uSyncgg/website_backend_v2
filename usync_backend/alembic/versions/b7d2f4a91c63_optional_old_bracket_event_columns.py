"""Make the old copies on bracket_events optional, as only events holds those facts now

Revision ID: b7d2f4a91c63
Revises: a6f4c0d92e58
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002: the app no longer reads or writes bracket_events' copies of an
event's shared facts, nor listed_lan_id, so rows created from now on leave them empty. Their checks,
unique constraint and indexes all accept empty values. The listing tables' old columns, status
included, already became optional when their facts moved. Rows from before keep their old values,
which go out of date, until a later migration drops the columns.

A LAN's venue is only on lan_events now. bracket_events.venue stays for other events, and is empty
for a new LAN.

The downgrade fills every copy from events, for brackets created since as well. A staff-built
bracket keeps the description it had if its event has none, as those were never copied to the event.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b7d2f4a91c63"
down_revision: str | Sequence[str] | None = "a6f4c0d92e58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ALTER COLUMN name DROP NOT NULL,
            ALTER COLUMN event_type DROP NOT NULL,
            ALTER COLUMN game_id DROP NOT NULL,
            ALTER COLUMN team_size DROP NOT NULL,
            ALTER COLUMN starts_at DROP NOT NULL,
            ALTER COLUMN description DROP NOT NULL
        """
    )


def downgrade() -> None:
    # A listed LAN can be cancelled on its own, with no reason, and then its bracket isn't.
    op.execute(
        """
        UPDATE public.bracket_events AS bracket
        SET name = event.name,
            event_type = event.event_type,
            host_profile_id = event.host_profile_id,
            game_id = event.game_id,
            team_size = event.team_size,
            starts_at = event.starts_at,
            description = CASE
                WHEN event.hosting = 'listed' AND event.description = ''
                    THEN coalesce(bracket.description, '')
                ELSE event.description
            END,
            cancelled_at = CASE WHEN event.cancel_reason IS NOT NULL THEN event.cancelled_at END,
            cancel_reason = event.cancel_reason,
            listed_lan_id = CASE WHEN event.hosting = 'listed' THEN event.id END,
            venue = coalesce(lan.location, bracket.venue)
        FROM public.events AS event
        LEFT JOIN public.lan_events AS lan ON lan.event_id = event.id
        WHERE event.id = bracket.event_id
        """
    )
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ALTER COLUMN name SET NOT NULL,
            ALTER COLUMN event_type SET NOT NULL,
            ALTER COLUMN game_id SET NOT NULL,
            ALTER COLUMN team_size SET NOT NULL,
            ALTER COLUMN starts_at SET NOT NULL,
            ALTER COLUMN description SET NOT NULL
        """
    )
