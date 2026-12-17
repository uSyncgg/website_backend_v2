"""Point staff-built brackets at their listed LAN's own event

Revision ID: b3d8e1f47a92
Revises: e92a5c7d1f36
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002: a bracket uSync staff built for a listed LAN belongs to that LAN's
event, so bracket_events.event_id takes the value of listed_lan_id, and every bracket now has one.
Nothing else on bracket_events changes, and no entry, seed, match, standing or chat does.

The LAN's event takes what only its bracket knew:

- its start time and team size. A bracket that starts on another day than the LAN did moves the
  first day the LAN shows.
- its host, whose account becomes the owner if the LAN has none.
- its cancellation, if it was cancelled. A LAN cancelled on its own stays cancelled, with no reason.

updated_at stays as it was, as nobody edited the listing. listed_lan_id stays until a later
migration drops it, but the app that ships with this doesn't read or write it.

It stops, changing nothing, and lists the brackets that don't match their LAN.

The downgrade takes those facts off the LANs that have a staff-built bracket, including ones built
since. What it can't restore exactly: such a LAN starts at noon on the first day it shows now; a LAN
cancelled on its own before its bracket was cancelled too is no longer cancelled; and its host's
account stays the owner only if it has an approved claim, so an owner set by hand is lost if it was
the host. A LAN whose bracket was deleted since keeps what it took.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3d8e1f47a92"
down_revision: str | Sequence[str] | None = "e92a5c7d1f36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# What stops the migration, as a condition on a staff-built bracket, its LAN and its host.
STOPS = {
    "name": "bracket.name <> event.name",
    "game": "bracket.game_id IS DISTINCT FROM event.game_id",
    "venue": "bracket.venue <> lan.location",
    "host": "event.host_profile_id <> bracket.host_profile_id",
    "owner (the LAN's isn't the bracket host's account)": "event.user_id <> host.account_id",
    "dates (the bracket starts after the LAN ends)": (
        "(bracket.starts_at AT TIME ZONE event.timezone)::date > event.end_date"
    ),
}


def upgrade() -> None:
    stop_if_a_bracket_doesnt_match_its_lan()
    op.execute(
        "UPDATE public.bracket_events SET event_id = listed_lan_id WHERE listed_lan_id IS NOT NULL"
    )
    # Off, or it would replace updated_at.
    op.execute("ALTER TABLE public.events DISABLE TRIGGER trg_events_updated_at")
    op.execute(
        """
        UPDATE public.events AS event
        SET starts_at = bracket.starts_at,
            team_size = bracket.team_size,
            host_profile_id = coalesce(bracket.host_profile_id, event.host_profile_id),
            user_id = coalesce(event.user_id, host.account_id),
            cancelled_at = coalesce(bracket.cancelled_at, event.cancelled_at),
            cancel_reason = coalesce(bracket.cancel_reason, event.cancel_reason)
        FROM public.bracket_events AS bracket
        LEFT JOIN public.profiles AS host ON host.id = bracket.host_profile_id
        WHERE bracket.listed_lan_id = event.id
        """
    )
    op.execute("ALTER TABLE public.events ENABLE TRIGGER trg_events_updated_at")
    op.execute(
        """
        ALTER TABLE public.bracket_events
            DROP CONSTRAINT ck_bracket_events_event,
            ALTER COLUMN event_id SET NOT NULL
        """
    )


def stop_if_a_bracket_doesnt_match_its_lan() -> None:
    problems = []
    for problem, mismatch in STOPS.items():
        public_ids = list(
            op.get_bind().scalars(
                sa.text(
                    f"""
                    SELECT bracket.public_id
                    FROM public.bracket_events AS bracket
                    JOIN public.events AS event ON event.id = bracket.listed_lan_id
                    JOIN public.lan_events AS lan ON lan.event_id = event.id
                    LEFT JOIN public.profiles AS host ON host.id = bracket.host_profile_id
                    WHERE {mismatch}
                    ORDER BY bracket.public_id
                    """
                )
            )
        )
        if public_ids:
            problems.append(f"{problem}: {', '.join(public_ids)}")
    if problems:
        raise ValueError(
            "Nothing was changed. These staff-built brackets don't match their listed LAN. Fix "
            "them first:\n- " + "\n- ".join(problems)
        )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ALTER COLUMN event_id DROP NOT NULL,
            ADD CONSTRAINT ck_bracket_events_event
                CHECK (event_id IS NOT NULL OR listed_lan_id IS NOT NULL)
        """
    )
    op.execute("ALTER TABLE public.events DISABLE TRIGGER trg_events_updated_at")
    op.execute(
        """
        UPDATE public.events AS event
        SET starts_at = (
                (event.starts_at AT TIME ZONE event.timezone)::date + time '12:00'
            ) AT TIME ZONE event.timezone,
            team_size = NULL,
            host_profile_id = NULL,
            user_id = CASE
                WHEN event.user_id <> host.account_id OR host.id IS NULL OR EXISTS (
                    SELECT FROM public.event_claims AS claim
                    WHERE claim.event_id = event.id
                    AND claim.account_id = event.user_id
                    AND claim.status = 'approved'
                ) THEN event.user_id
            END,
            cancelled_at = CASE WHEN event.cancel_reason IS NULL THEN event.cancelled_at END,
            cancel_reason = NULL
        FROM public.bracket_events AS bracket
        LEFT JOIN public.profiles AS host ON host.id = bracket.host_profile_id
        WHERE bracket.listed_lan_id = event.id
        """
    )
    op.execute("ALTER TABLE public.events ENABLE TRIGGER trg_events_updated_at")
    op.execute("UPDATE public.bracket_events SET event_id = NULL WHERE listed_lan_id IS NOT NULL")
