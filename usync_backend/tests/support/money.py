import uuid
from collections.abc import Mapping
from typing import Literal, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal
from app.models.wallet import LedgerAccounts, LedgerLines, LedgerTransactions, Wallets
from tests.support.accounts import Account

UsyncAccount = Literal["platform_revenue", "external"]
USYNC_ACCOUNTS: tuple[UsyncAccount, ...] = get_args(UsyncAccount)


async def fund_wallet(
    account: Account, *, deposited_cents: int = 0, earnings_cents: int = 0
) -> None:
    async with AsyncSessionLocal.begin() as db:
        await write_to_ledger(
            db,
            LedgerTransactions(kind="manual_credit", reason="Test funds", reference="test"),
            account,
            {
                "external": -(deposited_cents + earnings_cents),
                "wallet_deposited": deposited_cents,
                "wallet_earnings": earnings_cents,
            },
        )


async def write_to_ledger(
    db: AsyncSession,
    transaction: LedgerTransactions,
    account: Account,
    amounts: Mapping[str, int],
) -> None:
    """
    Writes one ledger transaction. `amounts` is in cents, by type of ledger account: the account's
    wallet's, uSync's own, and those of the transaction's event if it has one.
    """

    is_included = (Wallets.account_id == account.id) | LedgerAccounts.type.in_(USYNC_ACCOUNTS)
    if transaction.event_id is not None:
        is_included |= LedgerAccounts.event_id == transaction.event_id
    ledger_accounts = await db.execute(
        select(LedgerAccounts.type, LedgerAccounts.id)
        .outerjoin(Wallets, Wallets.id == LedgerAccounts.wallet_id)
        .where(is_included)
    )
    ids = {type_: id_ for type_, id_ in ledger_accounts}
    transaction.id = uuid.uuid4()
    db.add(transaction)
    await db.flush()
    db.add_all(
        LedgerLines(transaction_id=transaction.id, ledger_account_id=ids[type_], amount_cents=cents)
        for type_, cents in amounts.items()
        if cents
    )


async def usync_balance(ledger_account: UsyncAccount) -> int:
    """The balance, in cents, of one of uSync's own ledger accounts."""

    async with AsyncSessionLocal() as db:
        balance = await db.execute(
            select(LedgerAccounts.balance_cents).where(LedgerAccounts.type == ledger_account)
        )
        return balance.scalar_one()
