import os
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, contextmanager

import httpx
import pytest
from cachetools import TTLCache
from openai import AsyncOpenAI
from stripe import StripeClient
from supabase import acreate_client
from xdist import is_xdist_worker
from xdist.workermanage import WorkerController

from app.core.db import engine
from app.core.limiter import limiter
from main import app
from tests.support.accounts import Account, create_staff
from tests.support.fake_nominatim import FakeNominatim
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_realtime import FakeRealtime
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe
from tests.support.fake_supabase import FakeSupabase
from tests.support.local_database import DATABASE, DatabaseNotBuiltError, run_database, wipe
from tests.support.login import LoginKeys
from tests.support.outside_services import OutsideServices, finish_background_tasks


@contextmanager
def database_or_exit(copy_of: str | None = None) -> Iterator[None]:
    try:
        with run_database(copy_of):
            yield
    except DatabaseNotBuiltError as error:
        pytest.exit(str(error), 1)


def pytest_xdist_setupnodes(config: pytest.Config) -> None:
    """With parallel workers, builds the database they copy. This process runs no tests itself."""

    built = ExitStack()
    built.enter_context(database_or_exit())
    config.add_cleanup(built.close)


def pytest_configure_node(node: WorkerController) -> None:
    node.workerinput["built_database"] = DATABASE


@pytest.fixture(scope="session", autouse=True)
def migrated_database(request: pytest.FixtureRequest) -> Iterator[None]:
    copy_of = request.config.workerinput["built_database"] if is_xdist_worker(request) else None
    try:
        with database_or_exit(copy_of):
            yield
    except pytest.exit.Exception as stopped:
        # xdist doesn't pass on why a worker exited, only why its session failed.
        request.session.shouldfail = stopped.msg
        raise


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
async def staff() -> Account:
    """uSync staff who can't manage money."""

    return await create_staff(can_manage_money=False)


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
