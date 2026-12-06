import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import httpx
from sqlalchemy import select, update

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

    wallet = await _wallet(client, account)
    return WalletBalances(
        wallet["depositedCents"], wallet["earningsCents"], wallet["pendingWithdrawalCents"]
    )


async def wallet_is_frozen(client: httpx.AsyncClient, account: Account) -> bool:
    return (await _wallet(client, account))["frozen"]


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


async def _wallet(client: httpx.AsyncClient, account: Account) -> dict[str, Any]:
    response = await client.get("/wallet", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _update_wallet(account: Account, **columns: datetime) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(update(Wallets).where(Wallets.account_id == account.id).values(**columns))
