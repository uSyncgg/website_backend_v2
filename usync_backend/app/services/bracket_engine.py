"""
Pure bracket logic - the only copy. app.services.bracket_sync turns its output into
bracket_matches rows, and the API sends the built bracket to the frontend, which only draws it.

A bracket is built from (seeds + results); results come from the stored match rows. Swiss is the
exception that keeps its history: a round is paired once, stored, and passed back in as `fixed`
so it's never paired again (changing an earlier result only moves the standings).

Brackets and matches are plain dicts, described by BuiltBracket and Match below.
"""

import itertools
import math
from collections.abc import Callable
from typing import Generic, Literal, NotRequired, TypedDict, TypeGuard, TypeVar

BYE = "__bye__"

Side = Literal["a", "b"]
SIDES: tuple[Side, ...] = ("a", "b")


class _MatchBase(TypedDict):
    id: str
    round: int
    slot: int
    # Double elim only, and not on its winners bracket matches.
    bracket: NotRequired[Literal["losers", "grand"]]
    # Group stage matches only: the index of their group (0 is group A).
    group: NotRequired[int]


class Pairing(_MatchBase):
    """
    Who meets in a match, before it's known whether it's decided. A side is an entry id, BYE, or
    None while it waits on an earlier match.
    """

    a: str | None
    b: str | None


class UndecidedMatch(Pairing):
    """
    'pending' (waiting on an earlier match) or 'ready' (both sides known).
    """

    status: Literal["pending", "ready"]
    winner: None
    loser: None


class UnplayedMatch(Pairing):
    """
    'bye' (one side advances) or 'empty' (bye vs bye, so BYE is also the winner).
    """

    status: Literal["bye", "empty"]
    winner: str
    loser: str


class CompleteMatch(_MatchBase):
    a: str
    b: str
    status: Literal["complete"]
    scoreA: int
    scoreB: int
    forfeit: bool
    winner: str
    loser: str


# Checking a match's status tells mypy which of these it is.
Match = UndecidedMatch | UnplayedMatch | CompleteMatch


class MatchResult(TypedDict):
    """
    A decided match's score. It only counts while the match still has these two sides.
    """

    a: str
    b: str
    scoreA: int
    scoreB: int
    forfeit: bool


Results = dict[str, MatchResult]

# Swiss rounds already paired: {round: [(match id, side a, side b), ...]}.
FixedRounds = dict[int, list[tuple[str, str | None, str | None]]]


class StandingsRow(TypedDict):
    id: str
    seed: int
    played: int
    wins: int
    losses: int
    diff: int


class GroupStandingsRow(TypedDict):
    """
    One entrant's line in its group's standings. `diff` is maps won minus maps lost. `place` is
    shared by entrants the tiebreakers can't split, and those rows are `tied`.
    """

    id: str
    place: int
    played: int
    wins: int
    losses: int
    diff: int
    tied: bool


class GroupOf[AnyMatch](TypedDict):
    """One group of a group stage: a round robin between its entrants."""

    name: str
    entrants: list[str]
    rounds: list[list[AnyMatch]]
    standings: list[GroupStandingsRow]


MatchT = TypeVar("MatchT")
GroupT = TypeVar("GroupT")


# A generic TypedDict that extends this one must reuse these two type variables: Pydantic doesn't
# carry a subclass's own over, and would leave its matches and groups unchecked without an error.
class BracketOf(TypedDict, Generic[MatchT, GroupT]):  # noqa: UP046 - the [T] syntax can't share them
    # Double elim: the winners bracket. Groups + Double Elimination: its double elimination
    # bracket's winners bracket, empty until it's built.
    rounds: list[list[MatchT]]
    # Groups + Double Elimination: the group stage.
    groups: NotRequired[list[GroupT]]
    # Double elim.
    losersRounds: NotRequired[list[list[MatchT]]]
    grandFinal: NotRequired[list[MatchT]]
    # Single and double elim. None until it's decided.
    champion: NotRequired[str | None]
    # Round robin and swiss.
    standings: NotRequired[list[StandingsRow]]


# What the engine builds. bracket_sync fills the same shapes with its own matches for the API.
type Group = GroupOf[Match]
type BuiltBracket = BracketOf[Match, Group]


class PlayoffSeeds(TypedDict):
    """
    A group stage's confirmed playoff seeding (ADR backend-0005), seed 1 first: who starts in the
    winners bracket of its double elimination bracket, and who starts in the losers bracket.
    """

    winners: list[str]
    losers: list[str]


class MatchLinks(TypedDict):
    """
    The match, and side of it, that a match's winner and loser go to.
    """

    next: tuple[str, Side] | None
    loser_next: tuple[str, Side] | None


# Formats with a single deciding final, the only ones a different finals best of applies to.
FINAL_FORMATS = ("single_elim", "double_elim")
# A group stage (a round robin per group), then a double elimination bracket.
GROUPS_DOUBLE_ELIM = "groups_double_elim"
# The stage of a group stage's matches (bracket_matches.stage).
GROUP_STAGE = "group"


def has_group_stage(fmt: str) -> bool:
    return fmt == GROUPS_DOUBLE_ELIM


def has_double_elim(fmt: str) -> bool:
    """Plain double elimination, or the one after a group stage."""

    return fmt in ("double_elim", GROUPS_DOUBLE_ELIM)


def is_entrant(entrant_id: str | None) -> TypeGuard[str]:
    return bool(entrant_id) and entrant_id != BYE


def seed_placement(size: int) -> list[int]:
    order = [1]
    while len(order) < size:
        total = len(order) * 2 + 1
        order = [s for seed in order for s in (seed, total - seed)]
    return order


def _next_power_of_two(n: int) -> int:
    size = 2
    while size < n:
        size *= 2
    return size


def same_matchup(record: MatchResult, match: Pairing) -> bool:
    return record["a"] == match["a"] and record["b"] == match["b"]


def _decide(match: Pairing, results: Results) -> Match:
    a, b = match["a"], match["b"]
    if a == BYE and b == BYE:
        return UnplayedMatch(**match, status="empty", winner=BYE, loser=BYE)
    if a == BYE or b == BYE:
        other = b if a == BYE else a
        if not other:
            return UndecidedMatch(**match, status="pending", winner=None, loser=None)
        return UnplayedMatch(**match, status="bye", winner=other, loser=BYE)
    if not a or not b:
        return UndecidedMatch(**match, status="pending", winner=None, loser=None)
    r = results.get(match["id"])
    if r is None or not same_matchup(r, match):
        return UndecidedMatch(**match, status="ready", winner=None, loser=None)
    a_won = r["scoreA"] > r["scoreB"]
    return {
        **match,
        "a": a,
        "b": b,
        "status": "complete",
        "scoreA": r["scoreA"],
        "scoreB": r["scoreB"],
        "forfeit": bool(r.get("forfeit")),
        "winner": a if a_won else b,
        "loser": b if a_won else a,
    }


def build_single_elim(seeds: list[str], results: Results) -> BuiltBracket:
    if len(seeds) < 2:
        return {"rounds": [], "champion": None}
    size = _next_power_of_two(len(seeds))
    placement = seed_placement(size)

    def seed_at(n: int) -> str:
        return seeds[n - 1] if n - 1 < len(seeds) else BYE

    def make(mid: str, rnd: int, slot: int, a: str | None, b: str | None) -> Match:
        return _decide({"id": mid, "round": rnd, "slot": slot, "a": a, "b": b}, results)

    rounds = [
        [
            make(
                f"r0m{slot}",
                0,
                slot,
                seed_at(placement[slot * 2]),
                seed_at(placement[slot * 2 + 1]),
            )
            for slot in range(size // 2)
        ]
    ]
    rnd = 1
    while size // (2 ** (rnd + 1)) >= 1:
        prev = rounds[rnd - 1]
        rounds.append(
            [
                make(
                    f"r{rnd}m{slot}",
                    rnd,
                    slot,
                    prev[slot * 2]["winner"],
                    prev[slot * 2 + 1]["winner"],
                )
                for slot in range(len(prev) // 2)
            ]
        )
        rnd += 1

    final = rounds[-1][0]
    return {
        "rounds": rounds,
        "champion": final["winner"] if final["status"] == "complete" else None,
    }


def build_double_elim(
    seeds: list[str], results: Results, losers_entrants: list[str] | None = None
) -> BuiltBracket:
    """
    `losers_entrants` (seed 1 first) start in the losers bracket: its first round then has one
    match per winners round 1 match, the entrant dropping from it against a losers entrant (or a
    bye), and a halving round before the usual losers bracket. Losers seed 1 meets the entrant
    dropping from the winners round 1 match whose expected loser is the lowest seed (a bye
    first), and no losers entrant has more matches to play before the usual losers bracket than
    a worse one (see _place_losers_entrants). There can be at most one per winners round 1 match.
    """

    wb = build_single_elim(seeds, results)
    if not wb["rounds"]:
        return {"rounds": [], "losersRounds": [], "grandFinal": [], "champion": None}

    def make(
        mid: str,
        rnd: int,
        slot: int,
        a: str | None,
        b: str | None,
        bracket: Literal["losers", "grand"],
    ) -> Match:
        return _decide(
            {"id": mid, "round": rnd, "slot": slot, "a": a, "b": b, "bracket": bracket}, results
        )

    k = len(wb["rounds"])
    lr: list[list[Match]] = []
    first = wb["rounds"][0]
    if losers_entrants:
        if k < 2 or len(losers_entrants) > len(first):
            raise ValueError(
                f"{len(losers_entrants)} losers entrants don't fit a winners bracket of "
                f"{len(seeds)}."
            )
        lr.extend(_losers_entry_rounds(first, losers_entrants, len(seeds), make))
    elif k >= 2:
        lr.append(
            [
                make(f"l0m{i}", 0, i, first[i * 2]["loser"], first[i * 2 + 1]["loser"], "losers")
                for i in range(len(first) // 2)
            ]
        )
    if k >= 2:
        for j in range(1, k):
            prev = lr[-1]
            dropped = [m["loser"] for m in wb["rounds"][j]]
            ordered = list(reversed(dropped)) if j % 2 else dropped
            major = len(lr)
            lr.append(
                [
                    make(f"l{major}m{i}", major, i, ordered[i], m["winner"], "losers")
                    for i, m in enumerate(prev)
                ]
            )
            if j < k - 1:
                p = lr[-1]
                minor = len(lr)
                lr.append(
                    [
                        make(
                            f"l{minor}m{i}",
                            minor,
                            i,
                            p[i * 2]["winner"],
                            p[i * 2 + 1]["winner"],
                            "losers",
                        )
                        for i in range(len(p) // 2)
                    ]
                )

    wb_final = wb["rounds"][k - 1][0]
    wb_champ = wb_final["winner"] if wb_final["status"] == "complete" else None
    lb_champ = wb_final["loser"] if k == 1 else lr[-1][0]["winner"]

    gf1 = make("gf1", 0, 0, wb_champ, lb_champ, "grand")
    grand = [gf1]
    champion = None
    if gf1["status"] == "bye":
        champion = gf1["winner"]
    if gf1["status"] == "complete":
        if gf1["winner"] == wb_champ:
            champion = wb_champ
        else:
            gf2 = make("gf2", 1, 0, wb_champ, lb_champ, "grand")
            grand.append(gf2)
            if gf2["status"] == "complete":
                champion = gf2["winner"]

    return {"rounds": wb["rounds"], "losersRounds": lr, "grandFinal": grand, "champion": champion}


def _losers_entry_rounds(
    first: list[Match],
    losers_entrants: list[str],
    seed_count: int,
    make: Callable[[str, int, int, str | None, str | None, Literal["losers", "grand"]], Match],
) -> list[list[Match]]:
    """
    The losers bracket's first two rounds when entrants start in it: the entrants dropping from
    winners round 1 against the losers entrants (or byes), then a halving round, leaving as many
    entrants as the usual first losers round does.
    """

    opponent = _place_losers_entrants(first, losers_entrants)
    entry = [
        make(f"l0m{i}", 0, i, match["loser"], opponent.get(i, BYE), "losers")
        for i, match in enumerate(first)
    ]
    halving = [
        make(f"l1m{i}", 1, i, entry[i * 2]["winner"], entry[i * 2 + 1]["winner"], "losers")
        for i in range(len(entry) // 2)
    ]
    return [entry, halving]


def _place_losers_entrants(first: list[Match], losers_entrants: list[str]) -> dict[int, str]:
    """
    {winners round 1 match index: the losers entrant meeting the entrant dropping from it}.
    Each halving match takes two of those losers round 1 matches, so a losers entrant's path to
    the usual losers bracket depends on who else lands in its pair. In seed order, each losers
    entrant takes the free place whose pair holds the fewest entrants so far (fewest matches
    to play), then the pair that holds no better losers entrant (a worse one joins the worst),
    then the place whose expected loser is the lowest seed (byes first): a better losers
    entrant never has a longer path than a worse one.
    """

    placement = seed_placement(len(first) * 2)
    # Seeds past the field are byes, so a bye's "expected loser" is the lowest seed of all.
    expected_loser = [max(placement[i * 2], placement[i * 2 + 1]) for i in range(len(first))]
    has_dropper = [is_entrant(match["a"]) and is_entrant(match["b"]) for match in first]
    opponent: dict[int, str] = {}

    def pair_of(index: int) -> tuple[int, int]:
        start = index - index % 2
        return start, start + 1

    def entrants_in_pair(index: int) -> int:
        return sum(has_dropper[i] + (i in opponent) for i in pair_of(index))

    def best_losers_seed_in_pair(index: int) -> float:
        held = [losers_entrants.index(opponent[i]) for i in pair_of(index) if i in opponent]
        return min(held) if held else math.inf

    for entrant in losers_entrants:
        free = [index for index in range(len(first)) if index not in opponent]
        chosen = min(
            free,
            key=lambda index: (
                entrants_in_pair(index),
                -best_losers_seed_in_pair(index),
                -expected_loser[index],
            ),
        )
        opponent[chosen] = entrant
    return opponent


def build_round_robin(seeds: list[str], results: Results, code_prefix: str = "rr") -> BuiltBracket:
    if len(seeds) < 2:
        return {"rounds": []}
    players: list[str | None] = [*seeds, *([None] if len(seeds) % 2 else [])]
    n = len(players)
    rotating = players[1:]
    rounds = []
    for rnd in range(n - 1):
        lineup = [players[0], *rotating]
        matches = []
        for i in range(n // 2):
            a, b = lineup[i], lineup[n - 1 - i]
            if not a or not b:
                continue
            matches.append(
                _decide(
                    {"id": f"{code_prefix}{rnd}m{i}", "round": rnd, "slot": i, "a": a, "b": b},
                    results,
                )
            )
        rounds.append(matches)
        rotating.insert(0, rotating.pop())
    return {"rounds": rounds}


def snake_groups(seeds: list[str], group_count: int) -> list[list[str]]:
    """
    Seeds dealt into groups in snake order: 1 to A, 2 to B, ... then back from the last group
    (with 3 groups: 1 A, 2 B, 3 C, 4 C, 5 B, 6 A, 7 A ...). A count that doesn't divide evenly
    leaves the groups the last lap doesn't reach one short (7 in 2 groups: A 3, B 4); more groups
    than entrants leaves the last groups empty. Drafts show these; publishing refuses them.
    """

    groups: list[list[str]] = [[] for _ in range(group_count)]
    for index, seed in enumerate(seeds):
        lap, position = divmod(index, group_count)
        groups[position if lap % 2 == 0 else group_count - 1 - position].append(seed)
    return groups


def group_name(index: int) -> str:
    return chr(ord("A") + index)


def build_group_stage(seeds: list[str], results: Results, group_count: int) -> list[Group]:
    """
    Each group of the snake placement plays a round robin. Codes name the group, round and match
    ("g0r1m0": group A, round 1, match 0), so they never clash with the elimination codes.
    """

    groups: list[Group] = []
    for index, entrants in enumerate(snake_groups(seeds, group_count)):
        rounds = build_round_robin(entrants, results, code_prefix=f"g{index}r")["rounds"]
        matches = [match for round_ in rounds for match in round_]
        for match in matches:
            match["group"] = index
        groups.append(
            {
                "name": group_name(index),
                "entrants": entrants,
                "rounds": rounds,
                "standings": group_standings(entrants, matches),
            }
        )
    return groups


def group_standings(entrants: list[str], matches: list[Match]) -> list[GroupStandingsRow]:
    """
    A group's standings: most match wins first; two entrants level on wins are split by the
    match between them, and any other level entrants (or two that haven't met) by map
    differential. Entrants still level after that are flagged as tied and share a place, never
    split by seed: whoever builds the playoff settles it. A forfeit counts as the loss it was awarded as.
    """

    table: dict[str, GroupStandingsRow] = {
        entrant: {
            "id": entrant,
            "place": 0,
            "played": 0,
            "wins": 0,
            "losses": 0,
            "diff": 0,
            "tied": False,
        }
        for entrant in entrants
    }
    beat: set[tuple[str, str]] = set()
    for match in matches:
        if match["status"] != "complete":
            continue
        winner, loser = table[match["winner"]], table[match["loser"]]
        margin = abs(match["scoreA"] - match["scoreB"])
        winner["wins"] += 1
        winner["diff"] += margin
        loser["losses"] += 1
        loser["diff"] -= margin
        winner["played"] += 1
        loser["played"] += 1
        beat.add((match["winner"], match["loser"]))

    ranked: list[list[GroupStandingsRow]] = []  # runs of rows the tiebreakers can't split
    by_wins = sorted(table.values(), key=lambda row: -row["wins"])
    for _, level in itertools.groupby(by_wins, key=lambda row: row["wins"]):
        rows = list(level)
        if len(rows) == 2:
            first, second = rows
            if (second["id"], first["id"]) in beat:
                rows = [second, first]
            if {(first["id"], second["id"]), (second["id"], first["id"])} & beat:
                ranked.extend([[row] for row in rows])
                continue
        by_diff = sorted(rows, key=lambda row: -row["diff"])
        ranked.extend(
            list(run) for _, run in itertools.groupby(by_diff, key=lambda row: row["diff"])
        )

    standings: list[GroupStandingsRow] = []
    for run in ranked:
        place = len(standings) + 1
        for row in run:
            row["place"], row["tied"] = place, len(run) > 1
        standings.extend(run)
    return standings


def build_groups_double_elim(
    seeds: list[str], results: Results, group_count: int, playoff: PlayoffSeeds | None = None
) -> BuiltBracket:
    """
    The group stage, then the double elimination bracket from its stored playoff seeding. Whoever
    runs the event builds that once every group match is played (ADR backend-0005), so until then there's
    none.
    """

    groups = build_group_stage(seeds, results, group_count)
    if playoff is None:
        return {"rounds": [], "groups": groups, "champion": None}
    return {
        **build_double_elim(playoff["winners"], results, playoff["losers"]),
        "groups": groups,
    }


def standings_of(seeds: list[str], matches: list[Match]) -> list[StandingsRow]:
    table: dict[str, StandingsRow] = {
        sid: {"id": sid, "seed": i, "played": 0, "wins": 0, "losses": 0, "diff": 0}
        for i, sid in enumerate(seeds)
    }
    for m in matches:
        if m["status"] == "bye" and m["winner"] in table:
            table[m["winner"]]["wins"] += 1
            continue
        if m["status"] != "complete":
            continue
        margin = abs(m["scoreA"] - m["scoreB"])
        table[m["winner"]]["wins"] += 1
        table[m["winner"]]["diff"] += margin
        table[m["loser"]]["losses"] += 1
        table[m["loser"]]["diff"] -= margin
        table[m["a"]]["played"] += 1
        table[m["b"]]["played"] += 1
    return sorted(table.values(), key=lambda r: (-r["wins"], -r["diff"], r["seed"]))


PAIRING_BUDGET = 20000


def _pair_up(pool: list[str], played: Callable[[str, str], bool]) -> list[tuple[str, str]]:
    """
    Pairs a ranked list down the table with no rematches when that's possible (a bounded
    backtracking search, the same as bracket.js); otherwise pairs neighbours in order.
    """

    steps = 0

    def search(rest: list[str]) -> list[tuple[str, str]] | None:
        nonlocal steps
        if not rest:
            return []
        steps += 1
        if steps > PAIRING_BUDGET:
            return None
        a, others = rest[0], rest[1:]
        for j, b in enumerate(others):
            if played(a, b):
                continue
            tail = search(others[:j] + others[j + 1 :])
            if tail is not None:
                return [(a, b), *tail]
        return None

    found = search(pool)
    if found is not None:
        return found
    return [(pool[i], pool[i + 1]) for i in range(0, len(pool), 2)]


def swiss_round_count(n: int) -> int:
    return max(1, math.ceil(math.log2(n)))


def build_swiss(
    seeds: list[str], results: Results, fixed: FixedRounds | None = None
) -> BuiltBracket:
    """
    `fixed` holds rounds already paired and stored; those pairings
    are kept as they are. A new round is paired only once every match before it is played.
    """

    fixed = fixed or {}
    if len(seeds) < 2:
        return {"rounds": [], "standings": []}
    total = swiss_round_count(len(seeds))
    per_round = len(seeds) // 2
    rounds: list[list[Match]] = []
    byes: set[str | None] = set()
    met: set[str] = set()

    def key(a: str, b: str) -> str:
        return "|".join(sorted([a, b]))

    for rnd in range(total):
        prev = rounds[rnd - 1] if rnd else None
        if prev and any(m["status"] not in ("complete", "bye") for m in prev):
            rounds.append(
                [
                    {
                        "id": f"sw{rnd}m{i}",
                        "round": rnd,
                        "slot": i,
                        "a": None,
                        "b": None,
                        "status": "pending",
                        "winner": None,
                        "loser": None,
                    }
                    for i in range(per_round)
                ]
            )
            continue
        if rnd in fixed:
            matches: list[Match] = []
            for code, a, b in fixed[rnd]:
                if a and b:
                    met.add(key(a, b) if b != BYE else f"{a}|bye")
                if b == BYE:
                    byes.add(a)
                matches.append(
                    _decide(
                        {"id": code, "round": rnd, "slot": len(matches), "a": a, "b": b}, results
                    )
                )
            rounds.append(matches)
            continue
        pool = (
            list(seeds)
            if rnd == 0
            else [r["id"] for r in standings_of(seeds, [m for r in rounds for m in r])]
        )
        bye = None
        if len(pool) % 2:
            i = len(pool) - 1
            while i > 0 and pool[i] in byes:
                i -= 1
            bye = pool.pop(i)
            byes.add(bye)
        pairs = []
        if rnd == 0:
            half = len(pool) // 2
            pairs = [(pool[i], pool[i + half]) for i in range(half)]
        else:
            pairs = _pair_up(pool, lambda a, b: key(a, b) in met)
        matches = []
        for i, (a, b) in enumerate(pairs):
            met.add(key(a, b))
            matches.append(
                _decide({"id": f"sw{rnd}m{i}", "round": rnd, "slot": i, "a": a, "b": b}, results)
            )
        if bye:
            matches.append(
                _decide(
                    {"id": f"sw{rnd}bye", "round": rnd, "slot": len(pairs), "a": bye, "b": BYE},
                    results,
                )
            )
        rounds.append(matches)
    return {"rounds": rounds, "standings": standings_of(seeds, [m for r in rounds for m in r])}


def is_final_match(fmt: str, built: BuiltBracket, match: Match) -> bool:
    if has_double_elim(fmt):
        return match.get("bracket") == "grand"
    if fmt == "single_elim":
        return match["round"] == len(built["rounds"]) - 1
    return False


def build_bracket(
    fmt: str,
    seeds: list[str],
    results: Results,
    fixed: FixedRounds | None = None,
    group_count: int | None = None,
    playoff: PlayoffSeeds | None = None,
) -> BuiltBracket:
    """
    `fixed`: Swiss rounds already paired. `group_count`: required by a format with a group stage.
    `playoff`: its confirmed playoff seeding, once the playoff bracket is built.
    """

    if has_group_stage(fmt):
        if group_count is None:
            raise ValueError(f"The {fmt} format needs a group count.")
        return build_groups_double_elim(seeds, results, group_count, playoff)
    if fmt == "swiss":
        return build_swiss(seeds, results, fixed)
    if fmt == "round_robin":
        built = build_round_robin(seeds, results)
        return {**built, "standings": standings_of(seeds, [m for r in built["rounds"] for m in r])}
    if fmt == "double_elim":
        return build_double_elim(seeds, results)
    return build_single_elim(seeds, results)


def all_matches(built: BuiltBracket) -> list[Match]:
    return (
        [
            match
            for group in built.get("groups", [])
            for round_ in group["rounds"]
            for match in round_
        ]
        + [m for r in built["rounds"] for m in r]
        + [m for r in built.get("losersRounds", []) for m in r]
        + list(built.get("grandFinal", []))
    )


def find_match(built: BuiltBracket, match_id: str) -> Match | None:
    return next((m for m in all_matches(built) if m["id"] == match_id), None)


def progress(built: BuiltBracket) -> tuple[int, int]:
    playable = [m for m in all_matches(built) if m["status"] not in ("bye", "empty")]
    return sum(1 for m in playable if m["status"] == "complete"), len(playable)


def is_complete(fmt: str, built: BuiltBracket) -> bool:
    """Whether the event is decided: every match played, and with a group stage, the double
    elimination bracket after it too (its group matches alone can all be played first)."""

    if has_group_stage(fmt):
        return built.get("champion") is not None
    done, total = progress(built)
    return bool(total) and done == total


def ready_matches(built: BuiltBracket) -> list[Match]:
    return [m for m in all_matches(built) if m["status"] == "ready"]


def match_stage(fmt: str, match: Match) -> str:
    if "group" in match:
        return GROUP_STAGE
    if has_double_elim(fmt):
        return match.get("bracket", "winners")
    return "main"


def match_links(fmt: str, seed_count: int, losers_count: int = 0) -> dict[str, MatchLinks]:
    """
    {code: links} - where each match's winner and loser go, for elimination formats. Found by
    building the bracket once with placeholder results ("W:<code>" wins every match, "L:<code>"
    loses) and reading where each placeholder lands, so the links always match the builders
    above. The grand final reset (gf2) only exists when the losers-side player wins gf1, so
    nothing links into it. With a group stage, `seed_count` and `losers_count` are the sizes of
    its playoff seeding (group matches feed no match); no losers entrants means no playoff yet.
    """

    if has_group_stage(fmt):
        if not losers_count:
            return {}
    elif fmt not in FINAL_FORMATS or seed_count < 2:
        return {}

    global _decide
    real = _decide

    def symbolic(match: Pairing, results: Results) -> Match:
        a, b = match["a"], match["b"]
        if not a or not b or a == BYE or b == BYE:
            return real(match, {})
        return {
            **match,
            "a": a,
            "b": b,
            "status": "complete",
            "winner": f"W:{match['id']}",
            "loser": f"L:{match['id']}",
            "scoreA": 1,
            "scoreB": 0,
            "forfeit": False,
        }

    _decide = symbolic
    try:
        placeholders = [f"s{i}" for i in range(seed_count)]
        built = (
            build_double_elim(placeholders, {}, [f"t{i}" for i in range(losers_count)])
            if has_group_stage(fmt)
            else build_bracket(fmt, placeholders, {})
        )
    finally:
        _decide = real

    links: dict[str, MatchLinks] = {}
    for m in all_matches(built):
        links.setdefault(m["id"], {"next": None, "loser_next": None})
        if m["id"] == "gf2":
            continue
        for side in SIDES:
            value = m[side]
            if isinstance(value, str) and value[:2] in ("W:", "L:"):
                source = links.setdefault(value[2:], {"next": None, "loser_next": None})
                source["next" if value[0] == "W" else "loser_next"] = (m["id"], side)
    return links


def _rank(keys: dict[str, float]) -> list[tuple[str, int]]:
    """
    [(entrant, placement)] from {entrant: key}, best first: an entrant's placement is 1 + how many
    entrants have a strictly higher key, so equal keys share a placement (two 5ths, then 7th).
    """

    ordered = sorted(keys.items(), key=lambda kv: -kv[1])
    return [(eid, 1 + sum(1 for other in keys.values() if other > key)) for eid, key in ordered]


def _elim_keys(rounds: list[list[Match]], start: int = 0) -> dict[str, float]:
    """
    {entrant: round index + start} for everyone knocked out by a played match in these rounds.
    """

    out: dict[str, float] = {}
    for r, matches in enumerate(rounds):
        for m in matches:
            if m["status"] == "complete" and is_entrant(m["loser"]):
                out[m["loser"]] = r + start
    return out


def final_standings(
    fmt: str, seeds: list[str], built: BuiltBracket
) -> list[tuple[str, int]] | None:
    """
    Every entrant's final placement once the event is decided (None before), best first.
    Entrants knocked out at the same stage share a placement.
    - Single elim: 1st the champion, 2nd the finalist, 3rd the semifinal loser who lost to the
      champion, 4th the other semifinal loser (if the champion had a semifinal bye, the only
      semifinal loser is 3rd); earlier rounds share (quarterfinal losers are all 5th, ...).
    - Double elim (and Groups + Double Elimination, from its double elimination bracket only):
      1st the champion, 2nd the grand final loser, 3rd the losers final loser, 4th the losers
      semifinal loser; earlier losers rounds share.
    - Round robin / swiss: by wins, then score difference; entrants equal on both share.
    """

    if fmt in ("round_robin", "swiss"):
        done, total = progress(built)
        if not total or done < total:
            return None
        rows = built["standings"]
        return [
            (
                row["id"],
                1 + sum(1 for o in rows if (o["wins"], o["diff"]) > (row["wins"], row["diff"])),
            )
            for row in rows
        ]
    champion = built.get("champion")
    if not champion:
        return None
    if has_double_elim(fmt):
        lr = built.get("losersRounds", [])
        keys = _elim_keys(lr)
        gf = built["grandFinal"][-1]
        if gf["status"] == "complete" and is_entrant(gf["loser"]):
            keys[gf["loser"]] = len(lr)
        keys[champion] = len(lr) + 1
    else:
        rounds = built["rounds"]
        keys = _elim_keys(rounds)
        if len(rounds) >= 2:
            champions_semi = next((m for m in rounds[-2] if m["winner"] == champion), None)
            if champions_semi and champions_semi["status"] == "complete":
                keys[champions_semi["loser"]] = len(rounds) - 2 + 0.5
        keys[champion] = len(rounds)
    # Anyone the matches don't place (not possible in a finished bracket) goes last.
    for sid in seeds:
        keys.setdefault(sid, -1)
    return _rank(keys)


def placements(
    fmt: str, built: BuiltBracket, seeds: list[str] | None = None
) -> list[str | None] | None:
    """
    The podium for display once the event is decided: [1st, 2nd, 3rd] from final_standings (3rd
    may be None). In round robin / swiss, entrants sharing a place are listed by seed.
    """

    standings = final_standings(fmt, seeds if seeds is not None else _entrants(built), built)
    if standings is None:
        return None
    ids: list[str | None] = [eid for eid, _ in standings[:3]]
    return ids + [None] * (3 - len(ids))


def _entrants(built: BuiltBracket) -> list[str]:
    seen: list[str] = []
    for m in all_matches(built):
        for side in SIDES:
            entrant_id = m[side]
            if is_entrant(entrant_id) and entrant_id not in seen:
                seen.append(entrant_id)
    return seen
