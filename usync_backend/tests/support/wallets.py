import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import httpx
from sqlalchemy import select, text, update

from app.core.db import AsyncSessionLocal
from app.models.wallet import (
    LedgerAccounts,
    LedgerLines,
    LedgerTransactions,
    Wallets,
    Withdrawals,
)
from tests.support.accounts import Account


class WalletBalances(NamedTuple):
    deposited: int = 0
    earnings: int = 0
    pending_withdrawal: int = 0


async def wallet_balances(client: httpx.AsyncClient, account: Account) -> WalletBalances:
    """What the account sees in its wallet, in cents."""

    response = await client.get("/wallet", headers=account.headers)
    assert response.status_code == 200, response.text
    wallet = response.json()
    return WalletBalances(
        wallet["depositedCents"], wallet["earningsCents"], wallet["pendingWithdrawalCents"]
    )


async def turn_on_auto_pay(account: Account, *, lasts: timedelta = timedelta(days=7)) -> None:
    """A negative `lasts` gives auto-pay that has already run out."""

    await _update_wallet(account, auto_pay_until=datetime.now(UTC) + lasts)


async def freeze_wallet(account: Account) -> None:
    """Until it's frozen, a wallet can't be funded below zero."""

    await _update_wallet(account, frozen_at=datetime.now(UTC))


async def hold_pending_withdrawal(account: Account, cents: int) -> None:
    """Moves money the wallet already has from earnings to pending withdrawal."""

    async with AsyncSessionLocal.begin() as db:
        wallet = (
            await db.execute(select(Wallets).where(Wallets.account_id == account.id))
        ).scalar_one()
        ledger_accounts = await db.execute(
            select(LedgerAccounts.type, LedgerAccounts.id).where(
                LedgerAccounts.wallet_id == wallet.id
            )
        )
        ids = {type_: id_ for type_, id_ in ledger_accounts}
        withdrawal = Withdrawals(
            id=uuid.uuid4(),
            wallet_id=wallet.id,
            amount_cents=cents,
            requested_by_account_id=account.id,
            idempotency_key=str(uuid.uuid4()),
        )
        db.add(withdrawal)
        await db.flush()
        transaction = LedgerTransactions(
            id=uuid.uuid4(), kind="withdrawal_request", withdrawal_id=withdrawal.id
        )
        db.add(transaction)
        await db.flush()
        db.add_all(
            LedgerLines(
                transaction_id=transaction.id, ledger_account_id=ids[type_], amount_cents=amount
            )
            for type_, amount in [("wallet_earnings", -cents), ("wallet_pending_withdrawal", cents)]
        )


@asynccontextmanager
async def wallet_held(account: Account) -> AsyncIterator[None]:
    """
    Makes every request that spends from the wallet wait until this ends. Without it, the first of
    two simultaneous requests can finish before the second one starts.
    """

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            select(Wallets.id).where(Wallets.account_id == account.id).with_for_update()
        )
        yield


async def requests_waiting(count: int) -> None:
    """Returns once this many requests are waiting for a database lock."""

    async with asyncio.timeout(5):
        while await _waiting_connections() < count:
            await asyncio.sleep(0.02)


async def _waiting_connections() -> int:
    async with AsyncSessionLocal() as db:
        waiting = await db.execute(
            text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
        )
        return waiting.scalar_one()


async def _update_wallet(account: Account, **columns: datetime) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(update(Wallets).where(Wallets.account_id == account.id).values(**columns))
