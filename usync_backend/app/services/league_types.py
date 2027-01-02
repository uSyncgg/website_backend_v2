from app.models.host_data import LeagueEvents, LeagueParentEvents
from app.schemas.league_parents import LeagueType

# Apart from league_parents, which reads claims, and so listings, which have a League Type.


def league_type_of(league: LeagueParentEvents | LeagueEvents) -> LeagueType:
    if league.is_college:
        return "collegiate"
    return "high_school" if league.is_hs else "standard"
