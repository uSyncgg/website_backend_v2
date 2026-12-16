"""Give every hosted event its events row

Revision ID: e92a5c7d1f36
Revises: d41f6b8c2e07
Create Date: 2026-12-16

Home repo spec #168 / ADR 0002: events is the one identity of every event, and bracket_events.event_id
points at it. Every hosted event, cancelled and paid out ones too, gets an events row with the facts
it shares with other events, and a hosted LAN gets a lan_events row for its venue. Deleting an event
deletes its bracket; ledger entries and passes still refuse the delete.

- The owner is the host profile's account. An event that held money stays when its host profile is
  deleted, so it has no host to get an owner from: both stay empty. Nobody could manage it before
  either, and it's finished or cancelled, as a profile can't be deleted until its events are.
- The path is made from the name. The oldest event with a name gets the plain path, and later ones
  add the end of their public id. A league's path also avoids its game's league parents, which
  share the leagues' URLs.
- updated_at is when the event was created or cancelled, the last changes with a known time.

bracket_events keeps its own copy of the shared facts, still required, which the app writes
alongside events until a later migration. Brackets uSync staff built for a listed LAN get their
event_id in the next one, so it's optional until then.

It stops, changing nothing, and lists the hosted events with a blank name.

The downgrade deletes the hosted events' events rows. Nothing is lost but their owner and path, as
bracket_events has the rest, for events created since as well. It refuses if one has passes.
"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterator, Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e92a5c7d1f36"
down_revision: str | Sequence[str] | None = "d41f6b8c2e07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RESERVED_SLUGS = ("all", "call-of-duty-tournaments")


def upgrade() -> None:
    stop_if_a_name_is_blank()
    op.execute("ALTER TABLE public.bracket_events ADD COLUMN event_id uuid")
    add_events()
    op.execute(
        """
        ALTER TABLE public.bracket_events
            ADD CONSTRAINT bracket_events_event_id_fkey
                FOREIGN KEY (event_id) REFERENCES public.events (id) ON DELETE CASCADE,
            ADD CONSTRAINT uq_bracket_events_event_id UNIQUE (event_id),
            ADD CONSTRAINT ck_bracket_events_event
                CHECK (event_id IS NOT NULL OR listed_lan_id IS NOT NULL)
        """
    )


def stop_if_a_name_is_blank() -> None:
    blank = op.get_bind().scalars(
        sa.text(
            "SELECT public_id FROM public.bracket_events"
            " WHERE listed_lan_id IS NULL AND btrim(name) = '' ORDER BY public_id"
        )
    )
    public_ids = list(blank)
    if public_ids:
        raise ValueError(
            f"Nothing was changed. Name these hosted events first: {', '.join(public_ids)}"
        )


def add_events() -> None:
    op.execute("CREATE TEMPORARY TABLE hosted_paths (bracket_id uuid PRIMARY KEY, path text NOT NULL)")
    paths = hosted_paths()
    if paths:
        op.get_bind().execute(
            sa.text("INSERT INTO hosted_paths VALUES (:bracket_id, :path)"), paths
        )
    op.execute(
        """
        UPDATE public.bracket_events AS bracket
        SET event_id = gen_random_uuid()
        FROM hosted_paths
        WHERE hosted_paths.bracket_id = bracket.id
        """
    )
    op.execute(
        """
        INSERT INTO public.events (
            id, user_id, event_type, hosting, name, host_profile_id, game_id, path, starts_at,
            team_size, description, cancelled_at, cancel_reason, updated_at
        )
        SELECT
            bracket.event_id, host.account_id, bracket.event_type, 'hosted', bracket.name,
            bracket.host_profile_id, bracket.game_id, hosted_paths.path, bracket.starts_at,
            bracket.team_size, bracket.description, bracket.cancelled_at, bracket.cancel_reason,
            greatest(bracket.created_at, bracket.cancelled_at) AT TIME ZONE 'UTC'
        FROM public.bracket_events AS bracket
        JOIN hosted_paths ON hosted_paths.bracket_id = bracket.id
        LEFT JOIN public.profiles AS host ON host.id = bracket.host_profile_id
        """
    )
    op.execute(
        """
        INSERT INTO public.lan_events (event_id, location)
        SELECT bracket.event_id, bracket.venue
        FROM public.bracket_events AS bracket
        JOIN hosted_paths ON hosted_paths.bracket_id = bracket.id
        WHERE bracket.event_type = 'lan'
        """
    )
    op.execute("DROP TABLE hosted_paths")


def hosted_paths() -> list[dict[str, object]]:
    taken = taken_slugs()
    paths: list[dict[str, object]] = []
    hosted = op.get_bind().execute(
        sa.text(
            "SELECT id, public_id, name, event_type, game_id FROM public.bracket_events"
            " WHERE listed_lan_id IS NULL ORDER BY created_at, id"
        )
    )
    for event in hosted:
        shared_with = taken[unique_within(event.event_type, event.game_id)]
        slug = next(
            slug
            for slug in candidate_slugs(event.name, event.event_type, event.public_id)
            if slug not in shared_with and slug not in RESERVED_SLUGS
        )
        shared_with.add(slug)
        paths.append({"bracket_id": event.id, "path": f"/{slug}"})
    return paths


def unique_within(event_type: str, game_id: int | None) -> tuple[str, int | None]:
    return event_type, game_id if event_type == "league" else None


def taken_slugs() -> defaultdict[tuple[str, int | None], set[str]]:
    """The slugs in use, by what they have to be unique within."""

    # league_events too, as its paths may not be on events yet.
    used = op.get_bind().execute(
        sa.text(
            """
            SELECT event_type, game_id, path FROM public.events WHERE hosting IS NOT NULL
            UNION
            SELECT 'league', games.id, league.path FROM public.league_events AS league
            JOIN public.games ON games.name = league.game
            UNION
            SELECT 'league', games.id, parent.path FROM public.league_parent_events AS parent
            JOIN public.games ON games.name = parent.game
            """
        )
    )
    taken: defaultdict[tuple[str, int | None], set[str]] = defaultdict(set)
    for row in used:
        if row.path is not None:
            taken[unique_within(row.event_type, row.game_id)].add(row.path.strip("/").lower())
    return taken


def candidate_slugs(name: str, event_type: str, public_id: str) -> Iterator[str]:
    # A copy of app/services/event_paths.py, so later changes there don't change this migration.
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")
    if slug:
        yield slug
    yield f"{slug or event_type}-{public_id[-5:]}"
    # Public ids are unique, so this only fails if another event was named after this one.
    yield f"{slug or event_type}-{public_id}"


def downgrade() -> None:
    # First, or deleting the events would delete their brackets. Its constraints go with it.
    op.execute("ALTER TABLE public.bracket_events DROP COLUMN event_id")
    op.execute(
        "DELETE FROM public.lan_events USING public.events"
        " WHERE events.id = lan_events.event_id AND events.hosting = 'hosted'"
    )
    op.execute("DELETE FROM public.events WHERE hosting = 'hosted'")
