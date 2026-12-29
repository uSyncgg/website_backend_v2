import os
import subprocess
import sys
import uuid

import httpx
import pytest
import resend
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import AsyncSessionLocal, engine
from app.models.wallet import LedgerAccounts, LedgerLines, LedgerTransactions
from main import app
from tests.support.accounts import create_account
from tests.support.fake_resend import FakeResend
from tests.support.local_database import (
    BACKEND_DIR,
    REFERENCE_TABLES,
    NotTestDatabaseError,
    migrate,
    wipe,
)
from tests.support.login import login_token
from tests.support.money import fund_wallet, usync_balance
from tests.support.wallets import WalletBalances, wallet_balances

# Named like a run's database, so only the host or port can be why it's refused. Not this run's own
# name: these are test names too, which have to be the same in every parallel worker.
VALID_NAME = "usync_test_0123456789abcd"
OTHER_DATABASES = [
    f"db.supabase.invalid:54322/{VALID_NAME}",
    f"localhost:54322/{VALID_NAME}",
    f"127.0.0.1:5432/{VALID_NAME}",
    f"127.0.0.1:54322/{VALID_NAME}?host=db.supabase.invalid",
    "127.0.0.1:54322/postgres",
    "127.0.0.1:54322/usync_test_",
    f"127.0.0.1:54322/{VALID_NAME}_copy",
    "127.0.0.1:54322",
]


@pytest.mark.parametrize("database", OTHER_DATABASES)
async def test_refuses_to_wipe_any_other_database(database: str):
    with pytest.raises(NotTestDatabaseError):
        await wipe(create_async_engine(f"postgresql+asyncpg://postgres:postgres@{database}"))


@pytest.mark.parametrize("database", OTHER_DATABASES)
def test_refuses_to_migrate_any_other_database(database: str):
    with pytest.raises(NotTestDatabaseError):
        migrate(f"postgresql://postgres:postgres@{database}")


def test_ignores_database_settings_from_outside():
    elsewhere = "postgresql+asyncpg://postgres:postgres@db.supabase.invalid:5432/postgres"

    app_database = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, tests; from app.core.db import engine; print(engine.url.render_as_string(False), os.environ['SUPABASE_CONNECTION_URL'])",
        ],
        cwd=BACKEND_DIR,
        env=os.environ
        | {"ASYNC_SUPABASE_CONNECTION_URL": elsewhere, "SUPABASE_CONNECTION_URL": elsewhere},
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    app_url, migrations_url = app_database.split()
    name = app_url.rpartition("/")[2]
    assert name.startswith("usync_test_")
    assert app_url == f"postgresql+asyncpg://postgres:postgres@127.0.0.1:54322/{name}"
    assert migrations_url == f"postgresql://postgres:postgres@127.0.0.1:54322/{name}"


async def test_wipe_leaves_only_reference_rows():
    player = await create_account()
    await fund_wallet(player, deposited_cents=1000, earnings_cents=500)
    assert await usync_balance("external") == -1500

    await wipe(engine)

    async with engine.connect() as connection:
        tables = await connection.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        filled = {
            table
            for table in tables.all()
            if await connection.scalar(text(f'SELECT EXISTS (SELECT FROM public."{table}")'))
        }
        assert filled == {*REFERENCE_TABLES, "alembic_version", "ledger_accounts"}
        assert await connection.scalar(text("SELECT name FROM games WHERE key = 'halo'")) == "Halo"
        usync_accounts = await connection.execute(
            text("SELECT type, balance_cents FROM ledger_accounts ORDER BY type")
        )
        assert [tuple(row) for row in usync_accounts] == [("external", 0), ("platform_revenue", 0)]


@pytest.mark.parametrize("table", ["ledger_lines", "ledger_transactions", "ledger_accounts"])
async def test_ledger_rejects_deletes_after_a_wipe(table: str):
    await wipe(engine)
    player = await create_account()
    await fund_wallet(player, deposited_cents=1000)

    with pytest.raises(DBAPIError, match="append-only|never deleted"):
        async with AsyncSessionLocal.begin() as db:
            await db.execute(text(f"DELETE FROM {table}"))


async def test_ledger_rejects_an_unbalanced_transaction_after_a_wipe():
    await wipe(engine)
    async with AsyncSessionLocal() as db:
        ids = (await db.scalars(select(LedgerAccounts.id))).all()
        transaction = LedgerTransactions(
            id=uuid.uuid4(), kind="manual_credit", reason="Test", reference="test"
        )
        db.add(transaction)
        await db.flush()
        db.add_all(
            LedgerLines(transaction_id=transaction.id, ledger_account_id=id_, amount_cents=cents)
            for id_, cents in zip(ids, (-1000, 999), strict=True)
        )
        await db.flush()

        with pytest.raises(DBAPIError, match="does not balance"):
            await db.commit()


async def test_funded_wallet_shows_its_money(client: httpx.AsyncClient):
    player = await create_account()

    await fund_wallet(player, deposited_cents=1000, earnings_cents=500)

    assert await wallet_balances(client, player) == WalletBalances(deposited=1000, earnings=500)
    assert await usync_balance("external") == -1500


async def test_login_signed_with_another_key_is_refused(client: httpx.AsyncClient):
    player = await create_account()
    forged = login_token(player.id, player.email, ec.generate_private_key(ec.SECP256R1()))

    response = await client.get("/wallet", headers={"Authorization": f"Bearer {forged}"})

    assert response.status_code == 401


# Both run as the same account, so the second only passes if the first's requests are forgotten.
@pytest.mark.parametrize("run", [1, 2])
async def test_rate_limits_reset_between_tests(client: httpx.AsyncClient, run: int):
    token = login_token(uuid.UUID(int=1), "same-account@example.com")

    statuses = [
        (
            await client.post(
                "/wallet/deposits",
                json={"amountCents": 1, "idempotencyKey": str(uuid.uuid4())},
                headers={"Authorization": f"Bearer {token}"},
            )
        ).status_code
        for _ in range(11)
    ]

    assert statuses == [422] * 10 + [429]


async def test_emails_go_to_the_fake(fake_resend: FakeResend):
    await resend.Emails.send_async(
        {"from": "contact@usync.gg", "to": ["a@example.com"], "subject": "Hi", "html": "<p>Hi</p>"}
    )

    assert [email["subject"] for email in fake_resend.emails] == ["Hi"]


async def test_moderation_goes_to_the_fake():
    response = await app.state.openai.moderations.create(
        model="omni-moderation-latest", input=["Alpha"]
    )

    assert response.results[0].flagged is False


@pytest.mark.parametrize(
    ("example", "unexpected_calls"),
    [
        (
            "swallowed_outside_call.py",
            ["POST supabase.invalid/realtime/v1/api/broadcast"],
        ),
        (
            "swallowed_connections.py",
            ["connection to supabase.invalid", "connection to ('192.0.2.1', 443)"],
        ),
    ],
    ids=["httpx", "anything else"],
)
def test_an_outside_call_fails_the_test_even_if_the_app_catches_the_error(
    example: str, unexpected_calls: list[str]
):
    run = subprocess.run(
        [sys.executable, "-m", "pytest", f"tests/failing_examples/{example}"],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )

    assert run.returncode == 1, run.stdout
    # The examples' own checks pass: only the outside calls fail them.
    assert f"{len(unexpected_calls)} passed" in run.stdout
    for call in unexpected_calls:
        assert f"Unexpected outside calls: {call}" in run.stdout
