import uuid
from typing import Literal

from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.wallet import LedgerAccounts, LedgerLines, LedgerTransactions, Wallets
from tests.support.accounts import Account


async def fund_wallet(
    account: Account, *, deposited_cents: int = 0, earnings_cents: int = 0
) -> None:
    async with AsyncSessionLocal.begin() as db:
        ledger_accounts = await db.execute(
            select(LedgerAccounts.type, LedgerAccounts.id)
            .outerjoin(Wallets, Wallets.id == LedgerAccounts.wallet_id)
            .where((Wallets.account_id == account.id) | (LedgerAccounts.type == "external"))
        )
        ids = {type_: id_ for type_, id_ in ledger_accounts}
        transaction = LedgerTransactions(
            id=uuid.uuid4(), kind="manual_credit", reason="Test funds", reference="test"
        )
        db.add(transaction)
        await db.flush()
        amounts = {
            "external": -(deposited_cents + earnings_cents),
            "wallet_deposited": deposited_cents,
            "wallet_earnings": earnings_cents,
        }
        db.add_all(
            LedgerLines(
                transaction_id=transaction.id, ledger_account_id=ids[type_], amount_cents=cents
            )
            for type_, cents in amounts.items()
            if cents
        )


async def usync_balance(ledger_account: Literal["platform_revenue", "external"]) -> int:
    """The balance, in cents, of one of uSync's own ledger accounts."""

    async with AsyncSessionLocal() as db:
        balance = await db.execute(
            select(LedgerAccounts.balance_cents).where(LedgerAccounts.type == ledger_account)
        )
        return balance.scalar_one()
