"""Give leagues the seasons they run in, and make their old season text optional

Revision ID: d7f1a4c86e35
Revises: c3e8b5d2a917
Create Date: 2026-12-29

Home repo spec #173, ticket #319. A league gets seasons only if its text is, letter for letter, what
the API says of a league in those seasons, such as "Annual Spring and Fall Seasons". Its text is then
cleared, so each league has one or the other and none reads differently. Every other league keeps its
text until someone edits it, and this prints them. It never stops because of one.

To rehearse it, upgrade a copy of production and read what it prints.

The old app can't read a league without its text, so deploy the app right after this.

The downgrade writes the same text back. A league added since with only a start gets its start day as
its text.
"""

from collections.abc import Sequence
from itertools import combinations

import sqlalchemy as sa
from alembic import op

revision: str = "d7f1a4c86e35"
down_revision: str | Sequence[str] | None = "c3e8b5d2a917"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEASONS = ("spring", "summer", "fall", "winter")


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.league_events
            ADD COLUMN seasons text[] DEFAULT '{}' NOT NULL,
            ALTER COLUMN seasonality DROP NOT NULL
        """
    )
    for seasons in every_choice_of_seasons():
        op.get_bind().execute(
            sa.text(
                """
                UPDATE public.league_events SET seasons = :seasons, seasonality = NULL
                WHERE seasonality = :season_text
                """
            ),
            {"seasons": seasons, "season_text": text_for(seasons)},
        )
    op.execute(
        """
        ALTER TABLE public.league_events
            ADD CONSTRAINT ck_league_events_seasons CHECK (
                seasons <@ ARRAY['spring', 'summer', 'fall', 'winter']
            ),
            ADD CONSTRAINT ck_league_events_season_text CHECK (
                seasons = '{}' OR seasonality IS NULL
            )
        """
    )
    print_leagues_that_kept_their_text()


def print_leagues_that_kept_their_text() -> None:
    leagues = op.get_bind().execute(
        sa.text(
            """
            SELECT league.event_id, events.name, league.seasonality
            FROM public.league_events league
            JOIN public.events ON events.id = league.event_id
            ORDER BY league.seasonality, events.name, league.event_id
            """
        )
    )
    every_league = leagues.all()
    kept = [league for league in every_league if league.seasonality is not None]
    print(f"{len(every_league) - len(kept)} of {len(every_league)} leagues now have seasons.")
    if kept:
        print("These keep their text, as it doesn't name seasons exactly:")
    for league in kept:
        print(f"- {league.seasonality!r}: {league.name} ({league.event_id})")


def downgrade() -> None:
    op.execute("ALTER TABLE public.league_events DROP CONSTRAINT ck_league_events_season_text")
    for seasons in every_choice_of_seasons():
        op.get_bind().execute(
            sa.text(
                """
                UPDATE public.league_events SET seasonality = :season_text
                WHERE seasons <> '{}' AND seasons <@ :seasons AND seasons @> :seasons
                """
            ).bindparams(sa.bindparam("seasons", type_=sa.ARRAY(sa.Text))),
            {"seasons": seasons, "season_text": text_for(seasons)},
        )
    op.execute(
        """
        UPDATE public.league_events league
        SET seasonality = coalesce(
            to_char(
                events.starts_at AT TIME ZONE coalesce(events.timezone, 'America/New_York'),
                'FMMonth FMDD, YYYY'
            ),
            ''
        )
        FROM public.events
        WHERE events.id = league.event_id AND league.seasonality IS NULL
        """
    )
    # Dropping the column drops the other check too.
    op.execute(
        """
        ALTER TABLE public.league_events
            DROP COLUMN seasons,
            ALTER COLUMN seasonality SET NOT NULL
        """
    )


def every_choice_of_seasons() -> list[list[str]]:
    return [
        list(choice)
        for count in range(1, len(SEASONS) + 1)
        for choice in combinations(SEASONS, count)
    ]


def text_for(seasons: list[str]) -> str:
    """The API's wording when this was written. Kept here, as the app's can change."""

    names = [season.capitalize() for season in seasons]
    match names:
        case [only]:
            return f"Annual {only} Season"
        case [first, second]:
            return f"Annual {first} and {second} Seasons"
        case _:
            return f"Annual {', '.join(names[:-1])}, and {names[-1]} Seasons"
