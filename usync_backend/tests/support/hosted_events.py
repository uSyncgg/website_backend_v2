import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal, Protocol, get_args

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.brackets import (
    BracketEntries,
    BracketEntryPlayers,
    BracketEvents,
    Brackets,
    BracketSeeds,
)
from app.models.games import Games
from app.models.teams import TeamGames, TeamMembers, Teams
from app.models.wallet import (
    EntryPayments,
    LedgerAccounts,
    LedgerTransactions,
    Wallets,
)
from app.services.event_identity import NewEventFacts, add_hosted_event
from tests.support.accounts import Account, create_account
from tests.support.money import fund_wallet, write_to_ledger
from tests.support.responses import as_object, json_list, json_object
from tests.support.tournaments import with_game
from tests.support.whole_events import staff_cancel

EventAccount = Literal["event_pool", "event_guarantee"]
PayMode = Literal["team", "each"]
Side = Literal["a", "b"]

REGION_QUESTION = {"label": "Region", "type": "select", "options": "NA, EU", "required": True}
# Money settings as a host sends them.
ENTRY_FUNDED = {"entryFeeCents": 500, "prizeFunding": "entry_funded", "payoutStructure": [10_000]}
GUARANTEED = {"prizeFunding": "guaranteed", "guaranteeCents": 10_000, "payoutStructure": [10_000]}
FROZEN = (
    "Your wallet is frozen after a disputed deposit, so it can't pay guaranteed prizes. "
    "Contact uSync support."
)


class EventWithBracket(Protocol):
    """A hosted event, or a listed LAN's bracket: either is reached by its public id."""

    @property
    def public_id(self) -> str: ...


@dataclass(frozen=True)
class Team:
    id: uuid.UUID
    public_id: str
    name: str
    # The captains come first. The first one owns the team.
    players: tuple[Account, ...]

    @property
    def captain(self) -> Account:
        return self.players[0]


@dataclass(frozen=True)
class HostedEvent:
    id: uuid.UUID
    public_id: str
    name: str
    host: Account
    team_size: int
    entry_fee_cents: int | None


@dataclass(frozen=True)
class Entry:
    id: uuid.UUID
    team: Team


async def hosted_events(client: httpx.AsyncClient, account: Account) -> list[dict[str, Any]]:
    """The hosted events the account runs, as its hosting list shows them."""

    page = json_object(await client.get("/brackets/hosting", headers=account.headers))
    return [as_object(event) for event in page["events"]]


async def discover(client: httpx.AsyncClient, game: str, event_type: str) -> list[dict[str, Any]]:
    """The hosted events a game's public page lists."""

    page = await client.get("/brackets/discover", params={"game": game, "type": event_type})
    return [as_object(event) for event in json_object(page)["events"]]


async def create_team(players: int = 2, *, captains: int = 1) -> Team:
    unique = uuid.uuid4().hex[:12]
    team = Team(
        id=uuid.uuid4(),
        public_id=unique,
        name=f"team-{unique}",
        players=tuple([await create_account() for _ in range(players)]),
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(
            Teams(
                id=team.id,
                public_id=team.public_id,
                owner_profile_id=team.captain.profile_id,
                name=team.name,
                canonical_name=team.name,
            )
        )
        await db.flush()
        db.add(TeamGames(team_id=team.id, game_id=await _call_of_duty(db)))
        db.add_all(
            TeamMembers(
                team_id=team.id,
                profile_id=player.profile_id,
                role="captain" if number < captains else "player",
            )
            for number, player in enumerate(team.players)
        )
    return team


async def add_to_team(team: Team, player: Account) -> None:
    """Puts the account's profile on the team as a plain player."""

    async with AsyncSessionLocal.begin() as db:
        db.add(TeamMembers(team_id=team.id, profile_id=player.profile_id, role="player"))


async def backdate_membership(team: Team, player: Account, by: timedelta) -> None:
    """Moves when the player joined the team that much further back."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(TeamMembers)
            .where(TeamMembers.team_id == team.id)
            .where(TeamMembers.profile_id == player.profile_id)
            .values(joined_at=TeamMembers.joined_at - by)
        )


async def leave_team(client: httpx.AsyncClient, team: Team, player: Account) -> None:
    left = await client.post(f"/teams/{team.public_id}/leave", headers=player.headers)
    assert left.status_code == 204, left.text


async def create_event(
    *,
    team_size: int = 2,
    entry_fee_cents: int | None = None,
    guarantee_cents: int | None = None,
    guarantee_from_earnings_cents: int = 0,
    host_cut_bps: int = 0,
    payout_structure: tuple[int, ...] = (10_000,),
    **columns: Any,
) -> HostedEvent:
    """
    A hosted event with a new host and registration open. It's free, unless it's given an entry fee
    (entry-funded) or a guarantee (guaranteed, with or without an entry fee).

    The host starts with exactly the guarantee, from deposited funds unless told otherwise, and has
    paid it in. `columns` sets any other fact or bracket_events column, such as starts_at or
    min_entrants.
    """

    public_id = uuid.uuid4().hex[:12]
    name: str = columns.pop("name", f"event-{public_id}")
    facts = {
        "name": name,
        "event_type": "tournament",
        "starts_at": clock.now() + timedelta(days=7),
    }
    for fact in ("event_type", "starts_at", "description", "venue"):
        if fact in columns:
            facts[fact] = columns.pop(fact)
    event = HostedEvent(
        id=uuid.uuid4(),
        public_id=public_id,
        name=name,
        host=await create_account("host"),
        team_size=team_size,
        entry_fee_cents=entry_fee_cents,
    )
    money: dict[str, Any] = {}
    if guarantee_cents is not None:
        money = {"prize_funding": "guaranteed", "guarantee_cents": guarantee_cents}
    elif entry_fee_cents is not None:
        money = {"prize_funding": "entry_funded", "host_cut_bps": host_cut_bps}
    if money:
        money |= {"entry_fee_cents": entry_fee_cents, "payout_structure": list(payout_structure)}
    defaults = {"format": "single_elim", "best_of": 3}
    async with AsyncSessionLocal.begin() as db:
        await add_hosted_event(
            BracketEvents(id=event.id, public_id=event.public_id, **(defaults | money | columns)),
            NewEventFacts(
                owner_id=event.host.id,
                host_profile_id=event.host.profile_id,
                game_id=await _call_of_duty(db),
                team_size=team_size,
                **facts,
            ),
            db,
        )
    if guarantee_cents is not None:
        await fund_wallet(
            event.host,
            deposited_cents=guarantee_cents - guarantee_from_earnings_cents,
            earnings_cents=guarantee_from_earnings_cents,
        )
        async with AsyncSessionLocal.begin() as db:
            await _open_ledger_accounts(db, event)
            await write_to_ledger(
                db,
                LedgerTransactions(kind="guarantee_fund", event_id=event.id),
                event.host,
                {
                    "wallet_deposited": guarantee_from_earnings_cents - guarantee_cents,
                    "wallet_earnings": -guarantee_from_earnings_cents,
                    "event_guarantee": guarantee_cents,
                },
            )
    return event


async def add_entry(
    event: HostedEvent,
    team: Team,
    *,
    pay_mode: PayMode = "team",
    from_earnings_cents: Mapping[Account, int] | None = None,
) -> Entry:
    """
    Enters the team with its first players, and pays if there's an entry fee: the captain for the
    whole team, or each player their own.

    Payers are first given exactly what they pay. It's deposited funds, except the part
    `from_earnings_cents` lists for a payer.
    """

    entry = Entry(id=uuid.uuid4(), team=team)
    roster = team.players[: event.team_size]
    fee = event.entry_fee_cents
    earnings = from_earnings_cents or {}
    async with AsyncSessionLocal.begin() as db:
        db.add(
            BracketEntries(
                id=entry.id,
                event_id=event.id,
                profile_id=team.captain.profile_id,
                team_id=team.id,
                name=team.name if event.team_size > 1 else team.captain.username,
                email=team.captain.email,
                pay_mode=pay_mode if fee else None,
            )
        )
        await db.flush()
        db.add_all(
            BracketEntryPlayers(
                event_id=event.id,
                entry_id=entry.id,
                team_id=team.id,
                profile_id=player.profile_id,
            )
            for player in roster
        )
    if fee:
        payers = (team.captain,) if pay_mode == "team" else roster
        cents = fee * event.team_size if pay_mode == "team" else fee
        for payer in payers:
            await _pay_entry_fee(event, entry, payer, pay_mode, cents, earnings.get(payer, 0))
    return entry


async def pick_roster(
    client: httpx.AsyncClient, event: HostedEvent, team: Team, players: Sequence[Account]
) -> httpx.Response:
    """The team's captain changes who plays for its entry."""

    return await client.put(
        f"/brackets/{event.public_id}/registration/players",
        json={"players": [player.profile_public_id for player in players]},
        headers=team.captain.headers,
    )


async def add_entries(event: HostedEvent, count: int, players: int = 2) -> list[Entry]:
    """`count` new teams of `players`, each entered as add_entry enters it."""

    return [await add_entry(event, await create_team(players)) for _ in range(count)]


def entry_ids(entries: Iterable[Entry]) -> list[str]:
    """The entries' ids as the API takes and gives them, such as for seeding in this order."""

    return [str(entry.id) for entry in entries]


async def register(
    client: httpx.AsyncClient,
    event: HostedEvent,
    team: Team,
    pay_mode: PayMode | None = None,
    *,
    players: Sequence[Account] | None = None,
    answers: dict[str, str] | None = None,
    email: str | None = None,
) -> httpx.Response:
    """
    The team's captain registers it through the app, picking its first players and giving their
    own email, unless told which players or email. Without a pay mode, it's for a free event.
    """

    picked = team.players[: event.team_size] if players is None else players
    body: dict[str, Any] = {
        "teamId": team.public_id,
        "players": [player.profile_public_id for player in picked],
        "email": team.captain.email if email is None else email,
    }
    if answers is not None:
        body["answers"] = answers
    if pay_mode is not None:
        body["payMode"] = pay_mode
    return await client.post(
        f"/brackets/{event.public_id}/registration", json=body, headers=team.captain.headers
    )


async def pull_out(
    client: httpx.AsyncClient, event: HostedEvent, account: Account
) -> httpx.Response:
    return await client.delete(f"/brackets/{event.public_id}/registration", headers=account.headers)


async def entered_teams(client: httpx.AsyncClient, event: HostedEvent) -> list[str]:
    """The public ids of the teams the event page shows entered."""

    page = await event_page(client, event)
    return [entrant["teamId"] for entrant in page["entrants"]]


async def go_live(event: HostedEvent, entries: list[Entry]) -> None:
    """Publishes the event's bracket, seeded in the order given. It has no matches."""

    async with AsyncSessionLocal.begin() as db:
        bracket = Brackets(
            id=uuid.uuid4(),
            event_id=event.id,
            format="single_elim",
            status="published",
            published_at=clock.now(),
        )
        db.add(bracket)
        await db.flush()
        db.add_all(
            BracketSeeds(bracket_id=bracket.id, entry_id=entry.id, seed=seed)
            for seed, entry in enumerate(entries, start=1)
        )


async def save_draft_bracket(
    client: httpx.AsyncClient, event: EventWithBracket, seeds: Sequence[str], manager: Account
) -> httpx.Response:
    """The manager seeds the entrants (by id) in the order given."""

    return await client.put(
        f"/brackets/{event.public_id}/bracket", json={"seeds": list(seeds)}, headers=manager.headers
    )


async def publish_bracket(
    client: httpx.AsyncClient, event: EventWithBracket, manager: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/bracket/publish", headers=manager.headers
    )


async def seed_and_publish(
    client: httpx.AsyncClient, event: EventWithBracket, seeds: Sequence[str], manager: Account
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The manager's event page with the draft, then with the published bracket."""

    draft = json_object(await save_draft_bracket(client, event, seeds, manager))
    published = json_object(await publish_bracket(client, event, manager))
    return draft, published


async def live_event(client: httpx.AsyncClient, **columns: Any) -> tuple[HostedEvent, list[Entry]]:
    """
    A hosted event in play: r0m0 is the 1st against the 4th entry, r0m1 the 2nd and 3rd.
    `columns` are create_event's.
    """

    event = await create_event(team_size=2, **columns)
    entries = await add_entries(event, 4)
    await seed_and_publish(client, event, entry_ids(entries), event.host)
    return event, entries


@dataclass(frozen=True)
class PartlyPickedEntry:
    """An entry whose team has players it didn't pick: its owner and one plain member."""

    entry: Entry
    picked: tuple[Account, ...]
    unpicked_member: Account

    @property
    def owner(self) -> Account:
        return self.entry.team.captain


async def live_event_with_partly_picked_entry(
    client: httpx.AsyncClient,
) -> tuple[HostedEvent, list[Entry], PartlyPickedEntry]:
    """live_event, with its 1st entry partly picked."""

    event = await create_event(team_size=2)
    team = await create_team(players=4)
    _owner, *picked, unpicked_member = team.players
    entries = [await add_entry(event, team), *await add_entries(event, 3)]
    chosen = await pick_roster(client, event, team, picked)
    assert chosen.status_code == 200, chosen.text
    await seed_and_publish(client, event, entry_ids(entries), event.host)
    return event, entries, PartlyPickedEntry(entries[0], tuple(picked), unpicked_member)


def ready_matches(page: dict[str, Any]) -> list[str]:
    """The codes of the event page's matches that are ready to play."""

    return [code for code, match in page["bracket"]["matches"].items() if match["state"] == "ready"]


def pairings(page: dict[str, Any], entries: list[Entry]) -> list[list[tuple[int, int]]]:
    """Each round's matches with both sides known, as the seeds of their two sides."""

    seed = {str(entry.id): number for number, entry in enumerate(entries, start=1)}
    return [
        [(seed[match["a"]], seed[match["b"]]) for match in round_ if match["a"] and match["b"]]
        for round_ in page["bracket"]["built"]["rounds"]
    ]


async def report_score(
    client: httpx.AsyncClient, event: EventWithBracket, entry: Entry, score_a: int, score_b: int
) -> None:
    """The entry's captain reports the score of r0m0."""

    reported = await report_result(client, event, entry.team.captain, "r0m0", score_a, score_b)
    assert reported.status_code == 200, reported.text


async def report_result(
    client: httpx.AsyncClient,
    event: EventWithBracket,
    account: Account,
    match: str,
    score_a: int,
    score_b: int,
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/matches/{match}/reports",
        json={"scoreA": score_a, "scoreB": score_b},
        headers=account.headers,
    )


async def dispute_match_result(
    client: httpx.AsyncClient, event: EventWithBracket, match: str, account: Account
) -> httpx.Response:
    """The account's side disputes the match's result within its Dispute Window."""

    return await client.post(
        f"/brackets/{event.public_id}/matches/{match}/dispute", headers=account.headers
    )


def award(winner: Side, best_of: int) -> dict[str, Any]:
    """A ruling that gives the winner just enough games to win the match, and the loser none."""

    games = best_of // 2 + 1
    return {
        "action": "award",
        "scoreA": games if winner == "a" else 0,
        "scoreB": games if winner == "b" else 0,
    }


async def rule_on_match(
    client: httpx.AsyncClient,
    event: EventWithBracket,
    match: str,
    ruling: dict[str, Any],
    account: Account,
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/matches/{match}/ruling", json=ruling, headers=account.headers
    )


async def rule(
    client: httpx.AsyncClient,
    event: EventWithBracket,
    match: str,
    ruling: dict[str, Any],
    account: Account,
) -> dict[str, Any]:
    """The account's ruling on the match. Returns the event page."""

    return json_object(await rule_on_match(client, event, match, ruling, account))


async def decisions(
    client: httpx.AsyncClient, event: EventWithBracket, account: Account
) -> list[dict[str, Any]]:
    """The event's rulings and reverts, newest first, as the account sees them."""

    return json_list(
        await client.get(f"/brackets/{event.public_id}/decisions", headers=account.headers)
    )


async def revert_decision(
    client: httpx.AsyncClient, event: EventWithBracket, decision_id: str, account: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/decisions/{decision_id}/revert", headers=account.headers
    )


async def invite_event_admin(
    client: httpx.AsyncClient, event: EventWithBracket | str, inviter: Account, invited: Account
) -> httpx.Response:
    public_id = event if isinstance(event, str) else event.public_id
    return await client.post(
        f"/brackets/{public_id}/admins",
        json={"profile": invited.profile_public_id},
        headers=inviter.headers,
    )


async def admin_invites(client: httpx.AsyncClient, player: Account) -> list[dict[str, Any]]:
    """The invites to be an event admin the player hasn't answered."""

    return json_list(await client.get("/brackets/admin-invites", headers=player.headers))


async def accept_invite(
    client: httpx.AsyncClient, invited: Account, invite_id: str
) -> httpx.Response:
    """Accepts an invite to be an event admin."""

    return await client.post(
        f"/brackets/admin-invites/{invite_id}", json={"accept": True}, headers=invited.headers
    )


async def add_event_admin(client: httpx.AsyncClient, event: HostedEvent) -> Account:
    """A new account the host invites to be an event admin, who accepts."""

    return await add_event_admin_to(client, event, event.host)


async def add_event_admin_to(
    client: httpx.AsyncClient, event: EventWithBracket | str, inviter: Account
) -> Account:
    """
    add_event_admin, invited by whoever runs the event.

    ::param event the event, or its public id
    """

    admin = await create_account()
    invited = json_object(await invite_event_admin(client, event, inviter, admin))
    accepted = await accept_invite(client, admin, invited["admins"][0]["id"])
    assert accepted.status_code == 200, accepted.text
    return admin


async def delay(
    client: httpx.AsyncClient, public_id: str, account: Account, starts_at: str
) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/delays", json={"startsAt": starts_at}, headers=account.headers
    )


async def give_to(event: HostedEvent, owner: Account) -> None:
    """Changes the event's owner, but not the host it shows."""

    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(BracketEvents, event.id)).event.user_id = owner.id


async def event_balance(event: HostedEvent, ledger_account: EventAccount = "event_pool") -> int:
    """The balance, in cents, of an event's pool or guarantee. 0 if no money ever moved."""

    async with AsyncSessionLocal() as db:
        balance = await db.execute(
            select(LedgerAccounts.balance_cents)
            .where(LedgerAccounts.event_id == event.id)
            .where(LedgerAccounts.type == ledger_account)
        )
        return balance.scalar_one_or_none() or 0


async def assert_holds_no_money(event: HostedEvent) -> None:
    assert await event_balance(event, "event_pool") == 0
    assert await event_balance(event, "event_guarantee") == 0


async def event_page(
    client: httpx.AsyncClient, event: HostedEvent | str, account: Account | None = None
) -> dict[str, Any]:
    """The event (or its public id) as the account sees it, or a logged-out visitor."""

    public_id = event if isinstance(event, str) else event.public_id
    response = await client.get(
        f"/brackets/{public_id}", headers=account.headers if account else None
    )
    return json_object(response)


async def shown_entrant(
    client: httpx.AsyncClient, event: HostedEvent, team: Team
) -> dict[str, Any]:
    """The team's entrant on the event page, as the public sees it."""

    page = await event_page(client, event)
    [entrant] = [entrant for entrant in page["entrants"] if entrant["teamId"] == team.public_id]
    return entrant


async def cancel_as_host(client: httpx.AsyncClient, event: HostedEvent) -> httpx.Response:
    return await client.post(f"/brackets/{event.public_id}/cancel", headers=event.host.headers)


async def cancel_as_staff(
    client: httpx.AsyncClient, event: HostedEvent, account: Account
) -> httpx.Response:
    return await staff_cancel(client, event.public_id, account, reason="The host disappeared")


async def post_event(client: httpx.AsyncClient, host: Account, **settings: Any) -> httpx.Response:
    """The host posts a free tournament through the app, unless told otherwise."""

    body = {
        "hostProfile": host.profile_public_id,
        "name": "Friday Cup",
        "eventType": "tournament",
        "format": "single_elim",
        "teamSize": "4v4",
        "bestOf": 3,
        "startsAt": "2030-01-01T18:00:00Z",
    } | with_game(settings)
    if body["eventType"] == "lan":
        body.setdefault("venue", "Columbus, OH")
    return await client.post("/brackets", json=body, headers=host.headers)


async def posted(client: httpx.AsyncClient, host: Account, **settings: Any) -> str:
    """The new event's public id."""

    return json_object(await post_event(client, host, **settings))["id"]


async def _call_of_duty(db: AsyncSession) -> int:
    return (await db.execute(select(Games.id).where(Games.key == "call_of_duty"))).scalar_one()


async def _pay_entry_fee(
    event: HostedEvent,
    entry: Entry,
    payer: Account,
    pay_mode: PayMode,
    cents: int,
    from_earnings_cents: int,
) -> None:
    await fund_wallet(
        payer, deposited_cents=cents - from_earnings_cents, earnings_cents=from_earnings_cents
    )
    async with AsyncSessionLocal.begin() as db:
        wallet_id = (
            await db.execute(select(Wallets.id).where(Wallets.account_id == payer.id))
        ).scalar_one()
        payment = EntryPayments(
            id=uuid.uuid4(),
            event_id=event.id,
            entry_id=entry.id,
            profile_id=payer.profile_id if pay_mode == "each" else None,
            payer_wallet_id=wallet_id,
            covers="player" if pay_mode == "each" else "team",
            amount_cents=cents,
        )
        db.add(payment)
        await db.flush()
        await _open_ledger_accounts(db, event)
        await write_to_ledger(
            db,
            LedgerTransactions(kind="entry_fee", event_id=event.id, entry_payment_id=payment.id),
            payer,
            {
                "wallet_deposited": from_earnings_cents - cents,
                "wallet_earnings": -from_earnings_cents,
                "event_pool": cents,
            },
        )


async def _open_ledger_accounts(db: AsyncSession, event: HostedEvent) -> None:
    """Opens the event's pool and guarantee, unless they already are."""

    opened = await db.execute(select(LedgerAccounts.id).where(LedgerAccounts.event_id == event.id))
    if opened.first() is None:
        db.add_all(
            LedgerAccounts(type=type_, event_id=event.id) for type_ in get_args(EventAccount)
        )
        await db.flush()
