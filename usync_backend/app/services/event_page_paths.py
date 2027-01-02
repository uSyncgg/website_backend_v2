from app.models.host_data import Events, LeagueParentEvents, ListedEvent, WagerEvents
from app.services.event_identity import path_of

# Where Event Pages are on the site. The frontend's routes decide (its routePaths.ts, and games.ts
# for leagues), so a change there needs one here.

# The games' own part of their pages' addresses, by the games' names.
_GAME_SLUGS = {
    "Call of Duty": "call-of-duty",
    "Warzone": "warzone",
    "Halo": "halo",
    "CS2": "CS2",
    "League of Legends": "LoL",
    "Rocket League": "RocketLeague",
    "Valorant": "Valorant",
}


def event_page_path(event: Events, *, game: str | None = None) -> str | None:
    """
    The site path of an event's Event Page, such as "/tournaments/friday-cup". None for a hosted
    league, which only has its Bracket Page (ADR 0003).

    ::param event a listed or hosted event, not a listed platform or league parent
    ::param game the name of the event's game, which only a listed league needs
    """

    if event.event_type == "league" and event.hosting == "hosted":
        return None
    return own_event_page_path(event, game=game)


def own_event_page_path(event: Events, *, game: str | None = None) -> str:
    """
    event_page_path, for an event that has an Event Page: any listed one, and a hosted LAN or
    tournament.
    """

    match event.event_type:
        case "lan":
            return f"/lans{path_of(event)}"
        case "tournament":
            return f"/tournaments{path_of(event)}"
        case "league":
            if event.hosting == "hosted":
                raise ValueError(f"League {event.id} is hosted, so it has no Event Page")
            return f"{_game_path(game)}/leagues{path_of(event)}"
        case _:
            raise ValueError(f"Event {event.id} is a {event.event_type}, which has no Event Page")


def platform_page_path(listing: ListedEvent) -> str:
    """own_event_page_path, for a listed platform or league parent."""

    if isinstance(listing, LeagueParentEvents):
        section = "leagues"
    else:
        section = "wagers" if isinstance(listing, WagerEvents) else "head-to-head"
    return f"{_game_path(listing.game)}/{section}{platform_path(listing)}"


def platform_path(listing: ListedEvent) -> str:
    """A listed platform or league parent's own path, like an event's."""

    # Some league parents are stored without their leading slash.
    return f"/{listing.path.removeprefix('/')}"


def _game_path(game: str | None) -> str:
    if game not in _GAME_SLUGS:
        raise ValueError(f"The game {game} has no page on the site")
    return f"/games/{_GAME_SLUGS[game]}"
