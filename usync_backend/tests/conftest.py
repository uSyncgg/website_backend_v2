import os
import subprocess
from collections.abc import AsyncIterator

import httpx
import psycopg2
import pytest
from cachetools import TTLCache
from openai import AsyncOpenAI
from stripe import StripeClient
from supabase import acreate_client

from app.core.db import engine
from app.core.limiter import limiter
from main import app
from tests.support.fake_nominatim import FakeNominatim
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_realtime import FakeRealtime
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe
from tests.support.fake_supabase import FakeSupabase
from tests.support.local_database import migrate, reset_if_columns_run_out, wipe, wipe_if_migrated
from tests.support.login import LoginKeys
from tests.support.outside_services import OutsideServices, finish_background_tasks


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    try:
        reset_if_columns_run_out()
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.exit(
            "The local database has nearly reached Postgres's column limit, which migration tests"
            " use up, and couldn't be reset. Run `supabase db reset --local`, then try again.",
            1,
        )
    except psycopg2.OperationalError:
        pytest.exit("Couldn't reach the local database. Is `supabase start` running?", 1)
    try:
        # A run killed during a migration test can leave rows that a migration refuses.
        wipe_if_migrated()
        migrate()
    except (subprocess.CalledProcessError, psycopg2.OperationalError):
        pytest.exit("Couldn't migrate the local database. Is `supabase start` running?", 1)


@pytest.fixture(scope="session", autouse=True)
async def started_app(migrated_database: None) -> AsyncIterator[None]:
    """What main.py's lifespan sets up, without the sweepers and outside connections."""

    app.state.stripe = StripeClient(os.environ["STRIPE_TEST_KEY"])
    app.state.jwk_client = LoginKeys()
    app.state.supabase = await acreate_client(
        os.environ["SUPABASE_URL"], os.environ["SUPABASE_SECRET_KEY"]
    )
    app.state.openai = AsyncOpenAI(api_key=os.environ["OPENAI_SECRET_KEY"])
    yield
    await engine.dispose()


@pytest.fixture(autouse=True)
async def clean_start(started_app: None) -> None:
    await wipe(engine)
    limiter.reset()
    app.state.sitemap_cache = TTLCache(maxsize=1, ttl=3600)
    app.state.verified_cache = TTLCache(maxsize=100, ttl=3600)


@pytest.fixture(autouse=True)
async def outside_services(
    clean_start: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[OutsideServices]:
    services = OutsideServices()
    services.install(monkeypatch)
    yield services
    await finish_background_tasks()
    services.fail_if_unexpected()


@pytest.fixture
def fake_stripe(outside_services: OutsideServices) -> FakeStripe:
    return outside_services.stripe


@pytest.fixture
def fake_resend(outside_services: OutsideServices) -> FakeResend:
    return outside_services.resend


@pytest.fixture
def fake_openai(outside_services: OutsideServices) -> FakeOpenAI:
    return outside_services.openai


@pytest.fixture
def fake_nominatim(outside_services: OutsideServices) -> FakeNominatim:
    return outside_services.nominatim


@pytest.fixture
def fake_realtime(outside_services: OutsideServices) -> None:
    """For tests that post in a chat. Others aren't allowed to broadcast."""

    outside_services.allow("supabase.invalid", FakeRealtime())


@pytest.fixture
def storage(outside_services: OutsideServices) -> FakeSupabase:
    """For tests that upload files. Others aren't allowed to."""

    supabase = FakeSupabase()
    outside_services.allow("supabase.invalid", supabase)
    return supabase


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """
    Calls the app in-process. Each request gets its own database connection, so to make requests
    at the same time, asyncio.gather() them.
    """

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        yield client
