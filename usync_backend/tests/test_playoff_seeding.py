from app.services import bracket_engine as engine
from app.services.playoff_seeding import propose

# The playoff seeding service on its own (#163). Everything reachable through the API is tested
# in test_listed_lan_bracket_groups.py; this covers the one rule the API can't reach. Publishing
# only allows even groups, and every even split has a winners seeding that keeps same-group
# entrants apart, so falling back to strict order needs groups of different sizes.


def group(name: str, *finish: tuple[str, int]) -> engine.Group:
    """A finished group: (entrant, wins) in finishing order, with distinct places."""

    played = len(finish) - 1
    return {
        "name": name,
        "entrants": [entrant for entrant, _ in finish],
        "rounds": [],
        "standings": [
            {
                "id": entrant,
                "place": place,
                "played": played,
                "wins": wins,
                "losses": played - wins,
                "diff": 2 * wins - played,
                "tied": False,
            }
            for place, (entrant, wins) in enumerate(finish, start=1)
        ],
    }


def test_strict_seed_order_is_used_when_same_group_entrants_cant_be_kept_apart():
    # Winners: tier 1 is A1 and B1, then A2, then A3; round 1 is seed 1 v 4 and seed 2 v 3.
    # Seed 1 or 2 is A1, which then meets A2 or A3 whichever way tier 1 is ordered.
    groups = [
        group("A", ("A1", 3), ("A2", 2), ("A3", 1), ("A4", 0)),
        group("B", ("B1", 1), ("B2", 0)),
    ]

    proposal = propose(groups)

    assert proposal["winners"] == ["A1", "B1", "A2", "A3"]
    assert proposal["losers"] == ["B2", "A4"]
