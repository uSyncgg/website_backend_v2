import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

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

EventAccount = Literal["event_pool", "event_guarantee"]
PayMode = Literal["team", "each"]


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
    host: Account
    team_size: int
    entry_fee_cents: int | None


@dataclass(frozen=True)
class Entry:
    id: uuid.UUID
    team: Team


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


async def add_to_team(team: Team, profile_id: uuid.UUID) -> None:
    """Puts an existing profile on the team as a plain player."""

    async with AsyncSessionLocal.begin() as db:
        db.add(TeamMembers(team_id=team.id, profile_id=profile_id, role="player"))


async def let_membership_age(team: Team, player: Account, time: timedelta) -> None:
    """Moves when the player joined the team that much further back."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(TeamMembers)
            .where(TeamMembers.team_id == team.id)
            .where(TeamMembers.profile_id == player.profile_id)
            .values(joined_at=TeamMembers.joined_at - time)
        )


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

    event = HostedEvent(
        id=uuid.uuid4(),
        public_id=uuid.uuid4().hex[:12],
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
    facts = {
        "name": f"event-{event.public_id}",
        "event_type": "tournament",
        "starts_at": datetime.now(UTC) + timedelta(days=7),
    }
    for name in ("name", "event_type", "starts_at", "description", "venue"):
        if name in columns:
            facts[name] = columns.pop(name)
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


async def go_live(event: HostedEvent, entries: list[Entry]) -> None:
    """Publishes the event's bracket, seeded in the order given. It has no matches."""

    async with AsyncSessionLocal.begin() as db:
        bracket = Brackets(
            id=uuid.uuid4(),
            event_id=event.id,
            format="single_elim",
            status="published",
            published_at=datetime.now(UTC),
        )
        db.add(bracket)
        await db.flush()
        db.add_all(
            BracketSeeds(bracket_id=bracket.id, entry_id=entry.id, seed=seed)
            for seed, entry in enumerate(entries, start=1)
        )


async def seed_and_publish(
    client: httpx.AsyncClient, public_id: str, seeds: list[str], manager: Account
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The manager's event page with the draft, then with the published bracket."""

    url = f"/brackets/{public_id}/bracket"
    draft = await client.put(url, json={"seeds": seeds}, headers=manager.headers)
    assert draft.status_code == 200, draft.text
    published = await client.post(f"{url}/publish", headers=manager.headers)
    assert published.status_code == 200, published.text
    return draft.json(), published.json()


async def live_event(client: httpx.AsyncClient, **columns: Any) -> tuple[HostedEvent, list[Entry]]:
    """
    A hosted event in play: r0m0 is the 1st against the 4th entry, r0m1 the 2nd and 3rd.
    `columns` are create_event's.
    """

    event = await create_event(team_size=2, **columns)
    entries = [await add_entry(event, await create_team(players=2)) for _ in range(4)]
    await seed_and_publish(
        client, event.public_id, [str(entry.id) for entry in entries], event.host
    )
    return event, entries


async def report_score(
    client: httpx.AsyncClient, event: HostedEvent, entry: Entry, score_a: int, score_b: int
) -> None:
    """The entry's captain reports the score of r0m0."""

    reported = await report_result(client, event, entry.team.captain, "r0m0", score_a, score_b)
    assert reported.status_code == 200, reported.text


async def report_result(
    client: httpx.AsyncClient,
    event: HostedEvent,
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


async def rule_on_match(
    client: httpx.AsyncClient, public_id: str, match: str, ruling: dict[str, Any], account: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/matches/{match}/ruling", json=ruling, headers=account.headers
    )


async def rule(
    client: httpx.AsyncClient, public_id: str, code: str, ruling: dict[str, Any], account: Account
) -> dict[str, Any]:
    """The account's ruling on the match. Returns the event page."""

    response = await rule_on_match(client, public_id, code, ruling, account)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def add_event_admin(client: httpx.AsyncClient, event: HostedEvent) -> Account:
    admin = await create_account()
    invited = await client.post(
        f"/brackets/{event.public_id}/admins",
        json={"profile": admin.profile_public_id},
        headers=event.host.headers,
    )
    assert invited.status_code == 200, invited.text
    accepted = await client.post(
        f"/brackets/admin-invites/{invited.json()['admins'][0]['id']}",
        json={"accept": True},
        headers=admin.headers,
    )
    assert accepted.status_code == 200, accepted.text
    return admin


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
    assert response.status_code == 200, response.text
    return response.json()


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
    return await client.post(
        f"/admin/events/{event.public_id}/cancel",
        json={"reason": "The host disappeared"},
        headers=account.headers,
    )


async def post_event(client: httpx.AsyncClient, host: Account, **settings: Any) -> httpx.Response:
    """The host posts a free tournament through the app, unless told otherwise."""

    body = {
        "hostProfile": host.profile_public_id,
        "name": "Friday Cup",
        "eventType": "tournament",
        "game": "rocket_league",
        "format": "single_elim",
        "teamSize": "4v4",
        "bestOf": 3,
        "startsAt": "2030-01-01T18:00:00Z",
    } | settings
    if body["eventType"] == "lan":
        body.setdefault("venue", "Columbus, OH")
    return await client.post("/brackets", json=body, headers=host.headers)


async def posted(client: httpx.AsyncClient, host: Account, **settings: Any) -> str:
    """The new event's public id."""

    response = await post_event(client, host, **settings)
    assert response.status_code == 200, response.text
    return response.json()["id"]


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
