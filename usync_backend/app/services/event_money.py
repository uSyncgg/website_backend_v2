import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Literal, TypedDict, Unpack

from fastapi import HTTPException
from sqlalchemy import ColumnElement, NotNullable, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import FieldProblems, InvalidFields
from app.models.brackets import BracketEntries, BracketEntryPlayers, BracketEvents
from app.models.host_data import CancelReason, Events
from app.models.pass_orders import PassOrders
from app.models.users import Profiles
from app.models.wallet import (
    EVENT_ACCOUNT_TYPES,
    EntryPayments,
    LedgerAccounts,
    LedgerLines,
    LedgerTransactions,
    Wallets,
)
from app.schemas.brackets import MoneySettings
from app.services import PLATFORM_FEE_PERCENT, event_identity, ledger, pass_holds
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.entries import entries_of, entry_accounts
from app.services.event_identity import EventAndBracket
from app.services.naming import joined_names
from app.services.notifications import notify

# Event money (GLOSSARY.md): entry fees into an event's pool, a guaranteed prize held for the
# event, refunds and cancellations. Payouts (the pool and guarantee going to players and the host)
# are in app.services.payouts.
#
# Every function here runs inside the caller's transaction, after the caller has locked the
# event row, and never commits. Wallets are locked in id order, so two sign-ups sharing a payer
# can't deadlock. Every movement is backed by a unique key in Postgres:
# - entry fee / refund: one 'entry_fee' and one 'entry_refund' ledger transaction per payment;
# - one paid team payment per entry, and one paid payment per player per event;
# - guarantee: one 'guarantee_fund' and one 'guarantee_refund' per event.
# So a retry, a double click or two requests racing can't charge, refund or fund twice.
#
# Refunds put back exactly the lines the payment took (each bucket gets back what came out of it).
# There are no refunds once the bracket is published, except when the event is cancelled.

ENTRY_FEE_MIN_CENTS = 100
ENTRY_FEE_MAX_CENTS = 50_000
HOST_CUT_MAX_BPS = 5_000
MAX_PAID_PLACES = 16
AUTO_PAY_DAYS = (7, 30, 90)
MONEY_FIELDS = (
    "entry_fee_cents",
    "prize_funding",
    "guarantee_cents",
    "host_cut_bps",
    "payout_structure",
)
AUTO_CANCEL_BATCH = 50

POOL = "event_pool"
GUARANTEE = "event_guarantee"


class MoneyColumns(TypedDict):
    entry_fee_cents: int | None
    prize_funding: str | None
    guarantee_cents: int | None
    host_cut_bps: int | None
    payout_structure: list[int] | None


class EventMoney(TypedDict):
    entryFeeCents: int | None
    prizeFunding: str | None
    guaranteeCents: int | None
    guaranteeFunded: bool
    hostCutBps: int | None
    payoutStructure: list[int] | None
    platformFeeBps: int
    poolCents: int
    cancelledAt: str | None
    cancelReason: str | None
    payoutDueAt: str | None
    paidOutAt: str | None


# What an entry has paid: the whole team, or the profiles who've each paid (None once deleted).
EntryPaid = Literal["team"] | list[uuid.UUID | None]


class LedgerLink(TypedDict, total=False):
    entry_payment_id: uuid.UUID
    event_id: uuid.UUID


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


# ---- settings ----------------------------------------------------------------------------


def _check_payout_structure(shares: list[int] | None) -> list[int]:
    if not shares or len(shares) > MAX_PAID_PLACES:
        raise InvalidFields.one("payoutStructure", f"Pay between 1 and {MAX_PAID_PLACES} places.")
    problems = FieldProblems()
    if any(share < 100 for share in shares):
        problems.add(
            "payoutStructure",
            "Every paid place gets at least 1% of the prize pool, in whole hundredths of a percent.",
        )
    if any(lower_place > higher_place for higher_place, lower_place in pairwise(shares)):
        problems.add("payoutStructure", "A place can't be paid more than the place above it.")
    if sum(shares) != 10_000:
        problems.add("payoutStructure", "The payout percentages have to add up to 100%.")
    problems.raise_if_any()
    return shares


def _stored_settings(event: BracketEvents | None) -> MoneyColumns:
    if event is None:
        return {
            "entry_fee_cents": None,
            "prize_funding": None,
            "guarantee_cents": None,
            "host_cut_bps": None,
            "payout_structure": None,
        }
    return {
        "entry_fee_cents": event.entry_fee_cents,
        "prize_funding": event.prize_funding,
        "guarantee_cents": event.guarantee_cents,
        "host_cut_bps": event.host_cut_bps,
        "payout_structure": event.payout_structure,
    }


def money_settings(
    submitted: MoneySettings,
    current: BracketEvents | None = None,
    *,
    sells_passes: bool,
) -> MoneyColumns:
    """
    The five money settings after applying the ones the host sent to the event's current ones,
    checked and tidied, as column values. The same rules as Postgres's ck_bracket_events_money,
    with messages a host can act on. 0 or null entry fee = free.
    """

    merged = _stored_settings(current)
    sent = submitted.model_fields_set
    if "entry_fee_cents" in sent:
        merged["entry_fee_cents"] = submitted.entry_fee_cents
    if "prize_funding" in sent:
        merged["prize_funding"] = submitted.prize_funding
    if "guarantee_cents" in sent:
        merged["guarantee_cents"] = submitted.guarantee_cents
    if "host_cut_bps" in sent:
        merged["host_cut_bps"] = submitted.host_cut_bps
    if "payout_structure" in sent:
        merged["payout_structure"] = submitted.payout_structure
    fee = merged["entry_fee_cents"] or None
    funding = merged["prize_funding"] or None

    problems = FieldProblems()
    if fee is not None and not ENTRY_FEE_MIN_CENTS <= fee <= ENTRY_FEE_MAX_CENTS:
        problems.add(
            "entryFeeCents",
            f"Entry fees are {money(ENTRY_FEE_MIN_CENTS)} to {money(ENTRY_FEE_MAX_CENTS)} per player.",
        )
    if fee is not None and sells_passes:
        problems.add(
            "entryFeeCents", "An event can take wallet entry fees or sell passes, not both."
        )

    settings: MoneyColumns = {
        "entry_fee_cents": fee,
        "prize_funding": funding,
        "guarantee_cents": None,
        "host_cut_bps": None,
        "payout_structure": None,
    }
    if funding is None:
        if fee is not None:
            problems.add(
                "prizeFunding",
                "Choose how the prize is paid: guaranteed by you, or from the entry fees.",
            )
    elif funding == "entry_funded":
        if fee is None:
            problems.add("entryFeeCents", "A prize paid from entry fees needs an entry fee.")
        cut = merged["host_cut_bps"] or 0
        if not 0 <= cut <= HOST_CUT_MAX_BPS:
            problems.add("hostCutBps", "Your cut can be 0% to 50% of the entry fees.")
        settings["host_cut_bps"] = cut
    elif funding == "guaranteed":
        guarantee = merged["guarantee_cents"]
        if not guarantee or guarantee <= 0 or guarantee % 100:
            problems.add("guaranteeCents", "A guaranteed prize is a whole number of dollars.")
        settings["guarantee_cents"] = guarantee
    else:
        problems.add("prizeFunding", "Unknown prize funding.")
    if funding in ("entry_funded", "guaranteed"):
        with problems.gathering():
            settings["payout_structure"] = _check_payout_structure(merged["payout_structure"])
    problems.raise_if_any()
    return settings


def platform_fee_bps() -> int:
    return PLATFORM_FEE_PERCENT * 100


async def held_money(event_ids: Collection[uuid.UUID], db: AsyncSession) -> set[uuid.UUID]:
    """
    Which of the events (by events.id) ever held money: an entry fee, a guarantee or a pass, even
    if refunded since. Nobody can delete one that did, and only money staff can cancel it.
    """

    held = await db.scalars(
        select(BracketEvents.event_id)
        .join(LedgerAccounts, LedgerAccounts.event_id == BracketEvents.id)
        .where(BracketEvents.event_id.in_(event_ids))
        .union(
            select(PassOrders.event_id).where(
                PassOrders.event_id.in_(event_ids), pass_holds.ever_paid()
            )
        )
    )
    return set(held)


async def bracket_held_money(event_id: uuid.UUID, db: AsyncSession) -> bool:
    """
    Whether the bracket itself ever held money (entry fees or a guarantee), leaving out the event's
    passes: its ledger accounts open on the first movement. For what only touches the bracket: its
    money settings, and deleting a listed LAN's bracket. Everything else asks held_money.
    """

    return (
        await db.execute(
            select(LedgerAccounts.id).where(LedgerAccounts.event_id == event_id).limit(1)
        )
    ).first() is not None


async def check_settings_editable(event: BracketEvents, db: AsyncSession) -> None:
    """
    Money settings change only before anyone signs up and before any money moves. After that the
    host cancels the event (everyone's refunded) and posts a new one.
    """

    signed_up = (
        await db.execute(
            select(BracketEntries.id).where(BracketEntries.event_id == event.id).limit(1)
        )
    ).first()
    if signed_up or await bracket_held_money(event.id, db):
        raise HTTPException(
            status_code=409,
            detail=(
                "The entry fee and prize settings are locked once anyone signs up or money is paid in. "
                "To change them, cancel the event (everyone is refunded) and post a new one."
            ),
        )


# ---- accounts and wallets ----------------------------------------------------------------


async def event_accounts(event_id: uuid.UUID, db: AsyncSession) -> dict[str, LedgerAccounts]:
    """
    { 'event_pool': account, 'event_guarantee': account }, opened if this is the first movement.
    """

    await db.execute(
        pg_insert(LedgerAccounts)
        .values([{"type": t, "event_id": event_id} for t in EVENT_ACCOUNT_TYPES])
        .on_conflict_do_nothing(
            index_elements=["event_id", "type"], index_where=text("event_id IS NOT NULL")
        )
    )
    rows = (
        (
            await db.execute(
                select(LedgerAccounts)
                .where(LedgerAccounts.event_id == event_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return {a.type: a for a in rows}


async def _event_balances(event_id: uuid.UUID, db: AsyncSession) -> dict[str, int]:
    rows = (
        (
            await db.execute(
                select(LedgerAccounts.type, LedgerAccounts.balance_cents).where(
                    LedgerAccounts.event_id == event_id
                )
            )
        )
        .tuples()
        .all()
    )
    return dict(rows)


async def _lock_wallets(
    account_ids: Iterable[uuid.UUID | str | None], db: AsyncSession
) -> dict[str, Wallets]:
    """
    The accounts' wallets, row-locked in id order (a fixed order, so two transactions locking
    overlapping wallets can't deadlock). Keyed by account id as a string.
    """

    ids = {str(a) for a in account_ids if a}
    if not ids:
        return {}
    rows = (
        (
            await db.execute(
                select(Wallets)
                .where(Wallets.account_id.in_(ids))
                .order_by(Wallets.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return {str(w.account_id): w for w in rows}


async def _spendable(wallet: Wallets, db: AsyncSession) -> int:
    """
    What a wallet can pay right now: nothing while frozen, otherwise both buckets (never a
    Pending Withdrawal).
    """

    if wallet.frozen_at is not None:
        return 0
    accounts = await ledger.wallet_accounts(wallet.id, db)
    return sum(max(accounts[t].balance_cents, 0) for t in ledger.SPENDABLE)


def _frozen(cant_pay: str) -> HTTPException:
    """The refusal of a frozen wallet's own account, told what it can't pay for."""

    return HTTPException(
        status_code=409,
        detail=f"Your wallet is frozen after a disputed deposit, so it can't pay {cant_pay}. Contact uSync support.",
    )


def auto_pay_on(wallet: Wallets) -> bool:
    return wallet.auto_pay_until is not None and wallet.auto_pay_until > clock.now()


async def _take(
    wallet: Wallets,
    cents: int,
    into: LedgerAccounts,
    kind: str,
    db: AsyncSession,
    **link: Unpack[LedgerLink],
) -> None:
    """
    Moves `cents` from a wallet (Deposited Funds first, then Earnings) into an event account.
    """

    accounts = await ledger.wallet_accounts(wallet.id, db)
    await ledger.post(
        db, kind, ledger.take_from_buckets(accounts, cents) + [(into.id, cents)], **link
    )


async def _reverse(
    original: LedgerTransactions, kind: str, db: AsyncSession, **link: Unpack[LedgerLink]
) -> None:
    """
    Posts the exact opposite of a transaction: every bucket gets back what came out of it.
    """

    lines = (
        await db.execute(
            select(LedgerLines.ledger_account_id, LedgerLines.amount_cents).where(
                LedgerLines.transaction_id == original.id
            )
        )
    ).all()
    await ledger.post(db, kind, [(account_id, -cents) for account_id, cents in lines], **link)


# ---- entry fees --------------------------------------------------------------------------


@dataclass
class Charge:
    wallet: Wallets
    covers: str  # 'team' or 'player'
    profile_id: uuid.UUID | None
    cents: int


async def plan_charges(
    event: BracketEvents,
    pay_mode: str | None,
    user_id: str,
    players: list[Profiles],
    db: AsyncSession,
) -> list[Charge]:
    """
    Who pays what for an entry (or for the players newly picked into one), checked before
    anything is written. Locks the payers' wallets. Pay for Team: the signed in captain pays
    fee x team size. Each Pays Own: every player pays the fee from their own wallet, which needs
    Auto-Pay on unless it's the signed in account's own. Errors name the players who can't pay,
    never anyone's balance.
    """

    fee = event.entry_fee_cents
    if not fee:
        return []
    if pay_mode == "team":
        wallet = (await _lock_wallets([user_id], db)).get(str(user_id))
        cents = fee * event_identity.facts_of(event).team_size
        if wallet is None:
            raise HTTPException(
                status_code=409, detail="Make a player profile first: your wallet comes with it."
            )
        if wallet.frozen_at is not None:
            raise _frozen("entry fees")
        if await _spendable(wallet, db) < cents:
            raise HTTPException(
                status_code=409,
                detail=f"Your wallet doesn't have enough to pay the team's {money(cents)} entry. Add funds, then sign up.",
            )
        return [Charge(wallet, "team", None, cents)]
    if pay_mode != "each":
        raise HTTPException(
            status_code=422,
            detail="Choose who pays the entry fee: you for the whole team, or each player.",
        )

    wallets = await _lock_wallets([p.account_id for p in players], db)
    needed: dict[str, int] = {}
    for p in players:
        needed[str(p.account_id)] = needed.get(str(p.account_id), 0) + fee
    no_auto_pay, short = [], []
    for p in players:
        wallet = wallets.get(str(p.account_id))
        if wallet is None:
            short.append(p.username)
        elif str(p.account_id) != str(user_id) and not auto_pay_on(wallet):
            no_auto_pay.append(p.username)
        elif await _spendable(wallet, db) < needed[str(p.account_id)]:
            short.append(p.username)
    problems = []
    if no_auto_pay:
        problems.append(
            f"{joined_names(no_auto_pay)} {'needs' if len(set(no_auto_pay)) == 1 else 'need'} to turn on Auto-Pay"
        )
    if short:
        problems.append(
            f"{joined_names(short)} {'doesn' if len(set(short)) == 1 else 'don'}'t have enough in their wallet for the {money(fee)} entry fee"
        )
    if problems:
        raise HTTPException(
            status_code=409, detail="Can't take everyone's entry fee: " + "; ".join(problems) + "."
        )
    return [Charge(wallets[str(p.account_id)], "player", p.id, fee) for p in players]


async def apply_charges(
    event: BracketEvents, entry: BracketEntries, charges: list[Charge], db: AsyncSession
) -> None:
    """
    Takes the planned entry fees: an entry_payments row and an 'entry_fee' ledger transaction
    each. A unique violation here (the same player or entry paid twice) aborts the whole sign-up.
    """

    if not charges:
        return
    pool = (await event_accounts(event.id, db))[POOL]
    for c in charges:
        payment = EntryPayments(
            id=uuid.uuid4(),
            event_id=event.id,
            entry_id=entry.id,
            profile_id=c.profile_id,
            payer_wallet_id=c.wallet.id,
            covers=c.covers,
            amount_cents=c.cents,
            status="paid",
        )
        db.add(payment)
        await db.flush()
        await _take(
            c.wallet, c.cents, pool, "entry_fee", db, entry_payment_id=payment.id, event_id=event.id
        )
    # A receipt for each payer, with what they paid.
    paid: dict[uuid.UUID | None, int] = {}
    for c in charges:
        paid[c.wallet.account_id] = paid.get(c.wallet.account_id, 0) + c.cents
    for account_id, cents in paid.items():
        notify(
            db,
            [account_id],
            "entry_fee_paid",
            {
                "event_id": event.public_id,
                "event_name": event_identity.facts_of(event).name,
                "team_name": entry.name,
                "amount_cents": cents,
            },
        )


async def refund_payment(payment_id: uuid.UUID, event: BracketEvents, db: AsyncSession) -> int:
    """
    Refunds one payment if it's still paid; returns the cents refunded (0 if it already was).
    """

    payment = (
        (
            await db.execute(
                select(EntryPayments)
                .where(EntryPayments.id == payment_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )
    if payment is None or payment.status != "paid":
        return 0
    original = (
        (
            await db.execute(
                select(LedgerTransactions)
                .where(LedgerTransactions.entry_payment_id == payment.id)
                .where(LedgerTransactions.kind == "entry_fee")
            )
        )
        .scalars()
        .one()
    )
    await _reverse(original, "entry_refund", db, entry_payment_id=payment.id, event_id=event.id)
    payment.status, payment.refunded_at = "refunded", clock.now()
    await db.flush()
    account_id = (
        await db.execute(select(Wallets.account_id).where(Wallets.id == payment.payer_wallet_id))
    ).scalar()
    notify(
        db,
        [account_id],
        "entry_refunded",
        {
            "event_id": event.public_id,
            "event_name": event_identity.facts_of(event).name,
            "amount_cents": payment.amount_cents,
        },
    )
    return payment.amount_cents


async def _paid_ids(db: AsyncSession, *conditions: ColumnElement[bool]) -> list[uuid.UUID]:
    return list(
        (
            await db.execute(
                select(EntryPayments.id)
                .where(EntryPayments.status == "paid")
                .where(*conditions)
                .order_by(EntryPayments.id)
            )
        )
        .scalars()
        .all()
    )


async def refund_entry(event: BracketEvents, entry: BracketEntries, db: AsyncSession) -> int:
    """
    Everything paid for an entry goes back (it's leaving the event).
    """

    total = 0
    for payment_id in await _paid_ids(db, EntryPayments.entry_id == entry.id):
        total += await refund_payment(payment_id, event, db)
    return total


async def refund_unpicked(event: BracketEvents, entry: BracketEntries, db: AsyncSession) -> int:
    """
    Each Pays Own: a player who's no longer picked (swapped out, left the team, deleted their
    profile) gets their entry fee back. Pay for Team's one payment covers whoever plays.
    """

    if entry.pay_mode != "each":
        return 0
    picked = (
        select(BracketEntryPlayers.profile_id)
        .where(BracketEntryPlayers.entry_id == entry.id)
        .where(BracketEntryPlayers.profile_id.is_not(None))
    )
    total = 0
    for payment_id in await _paid_ids(
        db,
        EntryPayments.entry_id == entry.id,
        EntryPayments.covers == "player",
        or_(EntryPayments.profile_id.is_(None), EntryPayments.profile_id.not_in(picked)),
    ):
        total += await refund_payment(payment_id, event, db)
    return total


async def unpaid_players(
    entry: BracketEntries, players: list[Profiles], db: AsyncSession
) -> list[Profiles]:
    """
    Each Pays Own: the picked players who haven't paid for this entry yet.
    """

    if entry.pay_mode != "each":
        return []
    paid = set(
        (
            await db.execute(
                select(EntryPayments.profile_id)
                .where(EntryPayments.entry_id == entry.id)
                .where(EntryPayments.status == "paid")
            )
        )
        .scalars()
        .all()
    )
    return [p for p in players if p.id not in paid]


# ---- guaranteed prizes -------------------------------------------------------------------


async def _guarantee_txn(
    event: BracketEvents, kind: str, db: AsyncSession
) -> LedgerTransactions | None:
    return (
        (
            await db.execute(
                select(LedgerTransactions)
                .where(LedgerTransactions.event_id == event.id)
                .where(LedgerTransactions.kind == kind)
            )
        )
        .scalars()
        .first()
    )


def owner_account(event: BracketEvents) -> uuid.UUID | None:
    """
    The account whose wallet funds the event's guarantee and gets the host's share: its owner's
    (None if it has none). The profile shown as its host has no say.
    """

    return event.event.user_id


async def fund_guarantee(event: BracketEvents, db: AsyncSession) -> None:
    """
    A guaranteed event's prize moves from its owner's wallet into the event when sign-ups open.
    Once per event (unique per event and kind); doing it again is a no-op.
    """

    if event.prize_funding != "guaranteed" or await _guarantee_txn(event, "guarantee_fund", db):
        return
    account_id = owner_account(event)
    wallet = (await _lock_wallets([account_id], db)).get(str(account_id))
    cents = event.guarantee_cents
    if cents is None:
        # ck_bracket_events_money doesn't let a guaranteed event have no guarantee.
        raise RuntimeError(f"Guaranteed event {event.id} has no guarantee.")
    if wallet is not None and wallet.frozen_at is not None:
        raise _frozen("guaranteed prizes")
    if wallet is None or await _spendable(wallet, db) < cents:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Sign-ups open once your {money(cents)} guaranteed prize is paid in, and your wallet doesn't have enough. "
                "Add funds, then open sign-ups."
            ),
        )
    held = (await event_accounts(event.id, db))[GUARANTEE]
    await _take(wallet, cents, held, "guarantee_fund", db, event_id=event.id)


async def refund_guarantee(event: BracketEvents, db: AsyncSession) -> int:
    funded = await _guarantee_txn(event, "guarantee_fund", db)
    if funded is None or await _guarantee_txn(event, "guarantee_refund", db):
        return 0
    await _reverse(funded, "guarantee_refund", db, event_id=event.id)
    return event.guarantee_cents or 0


# ---- cancelling ----------------------------------------------------------------------------


async def cancel(target: EventAndBracket, reason: CancelReason, db: AsyncSession) -> None:
    """
    Calls a listed or hosted event off, bracket included: every paid entry fee and the guarantee go
    back to whoever paid them, sign-ups close, and those it concerns are told. The event stays
    (cancelled). The caller has locked the event, checked it isn't cancelled already, and commits.
    Passes aren't refunded here: see event_cancelling.
    """

    if target.bracket is not None:
        await _refund_everyone(target.bracket, db)
    lifecycle.cancel(target, reason)
    notify(
        db,
        await _told_of_cancel(target, reason, db),
        "event_cancelled",
        {"event_id": target.public_id, "event_name": target.name, "reason": reason},
    )


async def _refund_everyone(event: BracketEvents, db: AsyncSession) -> None:
    for payment_id in await _paid_ids(db, EntryPayments.event_id == event.id):
        await refund_payment(payment_id, event, db)
    await refund_guarantee(event, db)
    left = {t: c for t, c in (await _event_balances(event.id, db)).items() if c}
    if left:
        # Only possible if money moved outside this module: stop rather than strand it.
        raise RuntimeError(f"Event {event.id} still holds money after cancelling: {left}")


async def _told_of_cancel(
    target: EventAndBracket, reason: CancelReason, db: AsyncSession
) -> set[str]:
    """Everyone entered in and running the event."""

    event, bracket = target.event, target.bracket
    owner = {str(event.user_id)} if event.user_id else set()
    told = set(owner)
    if bracket is not None:
        entries = await entry_accounts(await entries_of(bracket.id, db), db)
        told.update(await permissions.manager_accounts(bracket, db), *entries.values())
    # A hosted event's owner also hears of their own cancel, as it refunds the guarantee.
    return told - owner if event.hosting == "listed" and reason == "host" else told


async def auto_cancel_due(db: AsyncSession) -> int:
    """
    The sweeper: events with money whose start time has come with fewer signed up than their
    minimum (and no published bracket) are cancelled and refunded. Locks each event with SKIP
    LOCKED, so it never waits on (or fights) a request working on the same event.
    """

    cancelled = 0
    for event in await event_identity.lock_events(
        lifecycle.auto_cancel_due(AUTO_CANCEL_BATCH), db, skip_locked=True
    ):
        signed_up = (
            await db.execute(
                select(func.count())
                .select_from(BracketEntries)
                .where(BracketEntries.event_id == event.id)
                .where(BracketEntries.status == "signed_up")
            )
        ).scalar() or 0
        if event.min_entrants is None:
            raise RuntimeError(f"Event {event.id} has no minimum, but was due to miss it.")
        if signed_up < event.min_entrants:
            await cancel(EventAndBracket(event.event, event), "min_entrants", db)
            cancelled += 1
    return cancelled


# ---- reading -------------------------------------------------------------------------------


async def event_money_out(event: BracketEvents, db: AsyncSession) -> EventMoney:
    balances = await _event_balances(event.id, db) if event.prize_funding else {}
    funded = bool(
        event.prize_funding == "guaranteed" and await _guarantee_txn(event, "guarantee_fund", db)
    )
    cancelled_at = event.event.cancelled_at
    return {
        "entryFeeCents": event.entry_fee_cents,
        "prizeFunding": event.prize_funding,
        "guaranteeCents": event.guarantee_cents,
        "guaranteeFunded": funded,
        "hostCutBps": event.host_cut_bps,
        "payoutStructure": event.payout_structure,
        "platformFeeBps": event.platform_fee_bps,
        "poolCents": balances.get(POOL, 0),
        "cancelledAt": cancelled_at.isoformat() if cancelled_at else None,
        "cancelReason": event.event.cancel_reason,
        "payoutDueAt": event.payout_due_at.isoformat() if event.payout_due_at else None,
        "paidOutAt": event.paid_out_at.isoformat() if event.paid_out_at else None,
    }


async def entry_payments_out(
    entry_ids: Collection[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, EntryPaid]:
    """
    { entry id: [profile ids who've paid (Each Pays Own)] or 'team' }, for showing who's paid.
    """

    out: dict[uuid.UUID, EntryPaid] = {}
    if not entry_ids:
        return out
    for entry_id, covers, profile_id in (
        await db.execute(
            select(EntryPayments.entry_id, EntryPayments.covers, EntryPayments.profile_id)
            .where(EntryPayments.entry_id.in_(entry_ids))
            .where(EntryPayments.status == "paid")
        )
    ).all():
        if covers == "team":
            out[entry_id] = "team"
        else:
            paid = out.setdefault(entry_id, [])
            if paid != "team":
                paid.append(profile_id)
    return out


# ---- deleting profiles and accounts ---------------------------------------------------------


async def check_hosts_can_go(profile_ids: Collection[uuid.UUID], db: AsyncSession) -> None:
    """
    A host profile can't be deleted while any event it hosts hasn't finished or been cancelled.
    """

    names = (
        (
            await db.execute(
                select(NotNullable(Events.name))
                .join(BracketEvents, BracketEvents.event_id == Events.id)
                .where(Events.host_profile_id.in_(profile_ids))
                .where(lifecycle.unfinished_clause())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    if names:
        raise HTTPException(
            status_code=409,
            detail=(
                f"You're hosting events that haven't finished: {joined_names(list(names))}. Finish or cancel them first."
            ),
        )


async def lock_account_events(
    user_id: str, profile_ids: Collection[uuid.UUID], db: AsyncSession
) -> None:
    """
    Before an account is deleted: locks every event, listed or hosted, that it owns or its profiles
    host. Deleting the account takes it off the events it owns, so Postgres would lock its users row
    before them, and deadlock with a change to one of them that notifies the account.
    """

    theirs = or_(Events.user_id == uuid.UUID(user_id), Events.host_profile_id.in_(profile_ids))
    await event_identity.lock_events_where(theirs, db)
    await event_identity.lock_events(
        select(BracketEvents).join(BracketEvents.event).where(theirs), db
    )


async def delete_free_hosted_events(
    user_id: str, profile_ids: Collection[uuid.UUID], db: AsyncSession
) -> None:
    """
    Events the profiles host that never held money go with them (as they always have); events
    that held money stay, hostless, so their money history stays whole. So do hosted events with
    passes, sold or not, and events another account owns.

    Deleting a profile then takes it off the events that stay, so all of them are locked here
    first: Postgres would lock each one's bracket before its event.
    """

    hosted = await event_identity.lock_events(
        select(BracketEvents)
        .join(BracketEvents.event)
        .where(Events.host_profile_id.in_(profile_ids)),
        db,
    )
    kept = await held_money([event.event_id for event in hosted], db)
    kept |= await event_identity.hosted_with_passes(hosted, db)
    free = [
        event
        for event in hosted
        if permissions.owns_event(user_id, event.event) and event.event_id not in kept
    ]
    await event_identity.delete_events(free, db)


async def check_players_can_go(profile_ids: Collection[uuid.UUID], db: AsyncSession) -> None:
    """
    A profile playing in an event with money whose bracket is live (rosters locked) can't be
    deleted until the event finishes: its share of a prize would have nowhere to go.
    """

    names = (
        (
            await db.execute(
                select(NotNullable(Events.name))
                .join(BracketEvents, BracketEvents.event_id == Events.id)
                .join(BracketEntryPlayers, BracketEntryPlayers.event_id == BracketEvents.id)
                .where(BracketEntryPlayers.profile_id.in_(profile_ids))
                .where(BracketEvents.prize_funding.is_not(None))
                .where(lifecycle.unfinished_clause())
                .where(lifecycle.bracket_published_clause())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    if names:
        raise HTTPException(
            status_code=409,
            detail=(
                f"You're playing in events with prize money that haven't finished: {joined_names(list(names))}. Wait until they're done."
            ),
        )


async def check_account_can_go(user_id: str, db: AsyncSession) -> None:
    """
    Before an account is deleted: nothing it hosts is unfinished, none of its profiles plays in a
    live event with money, and it has no entry fee paid into an event that hasn't finished or been
    cancelled (withdraw from it first; the refund then has to be spent or withdrawn too).
    """

    profile_ids = set(
        (await db.execute(select(Profiles.id).where(Profiles.account_id == user_id)))
        .scalars()
        .all()
    )
    if profile_ids:
        await check_hosts_can_go(profile_ids, db)
        await check_players_can_go(profile_ids, db)
    names = (
        (
            await db.execute(
                select(NotNullable(Events.name))
                .join(BracketEvents, BracketEvents.event_id == Events.id)
                .join(EntryPayments, EntryPayments.event_id == BracketEvents.id)
                .join(Wallets, Wallets.id == EntryPayments.payer_wallet_id)
                .where(Wallets.account_id == user_id)
                .where(EntryPayments.status == "paid")
                .where(lifecycle.unfinished_clause())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    if names:
        raise HTTPException(
            status_code=409,
            detail=(
                f"You've paid entry fees for events that haven't finished: {joined_names(list(names))}. "
                "Withdraw from them (you'll be refunded) or wait until they're done."
            ),
        )


# ---- Auto-Pay ------------------------------------------------------------------------------


async def set_auto_pay(user_id: str, days: int, db: AsyncSession) -> datetime | None:
    """
    Turns Auto-Pay on for 7, 30 or 90 days from now, or off (0).
    """

    if days and days not in AUTO_PAY_DAYS:
        raise HTTPException(status_code=422, detail="Auto-Pay lasts 7, 30 or 90 days.")
    wallet = await ledger.wallet_of(user_id, db, lock=True)
    wallet.auto_pay_until = clock.now() + timedelta(days=days) if days else None
    await db.commit()
    return wallet.auto_pay_until
