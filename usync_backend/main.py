import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from cachetools import TTLCache
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from jwt import PyJWKClient
from openai import AsyncOpenAI
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIASGIMiddleware
from stripe import StripeClient

from app.core.db import AsyncSessionLocal, engine
from app.core.dependencies import ListingCaches
from app.core.error_handlers import domain_error_handler
from app.core.errors import DomainError
from app.core.limiter import limiter, rate_limit_exceeded_handler
from app.core.middleware import add_process_time
from app.core.settings import require_settings, required_setting
from app.core.supabase import connect_supabase
from app.routers import (
    addresses,
    admin,
    brackets,
    chats,
    claim_review,
    event_claims,
    event_drafts,
    events,
    healthcheck,
    league_parents,
    pass_orders,
    sitemap,
    teams,
    tournaments,
    users,
    wallet,
    webhooks,
)
from app.services import (
    EVENT_TYPES,
    GAMES,
    STRIPE_SECRET_KEY,
    STRIPE_SECRET_KEY_VARIABLE,
    STRIPE_WEBHOOK_SECRET_VARIABLE,
)
from app.services.address_lookup import CONTACT_VARIABLE as ADDRESS_LOOKUP_CONTACT_VARIABLE
from app.services.city_pins import run_city_pin_sweeper
from app.services.events import populate_verified_events_cache, populate_verified_events_type_cache
from app.services.pass_holds import run_hold_sweeper
from app.services.sitemap import get_sitemap_xml
from app.services.sweeper import run_bracket_sweeper

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


REQUIRED_SETTINGS = (
    "ASYNC_SUPABASE_CONNECTION_URL",
    "SUPABASE_URL",
    "SUPABASE_SECRET_KEY",
    "SUPABASE_JWTK_URL",
    STRIPE_SECRET_KEY_VARIABLE,
    STRIPE_WEBHOOK_SECRET_VARIABLE,
    "SITEMAP_INVALIDATION_TOKEN",
    "RESEND_API_KEY",
    "OPENAI_SECRET_KEY",
    ADDRESS_LOOKUP_CONTACT_VARIABLE,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Creating functionality for the lifespan of the backend application in order to know when
    to spin down resources and what to do upon startup.

    ::param app the FastAPI application.
    """

    require_settings(REQUIRED_SETTINGS)

    app.state.stripe = StripeClient(STRIPE_SECRET_KEY)
    app.state.sitemap_cache = TTLCache(maxsize=1, ttl=3600)
    app.state.verified_cache = TTLCache(maxsize=len(GAMES) + len(EVENT_TYPES), ttl=3600)
    app.state.jwk_client = PyJWKClient(required_setting("SUPABASE_JWTK_URL"), cache_keys=True)
    app.state.supabase = await connect_supabase()
    app.state.openai = AsyncOpenAI(
        api_key=required_setting("OPENAI_SECRET_KEY"), timeout=10.0, max_retries=2
    )

    async with AsyncSessionLocal() as db:
        await get_sitemap_xml(db, app.state.sitemap_cache)
        await populate_verified_events_cache(db, app.state.verified_cache)
        await populate_verified_events_type_cache(db, app.state.verified_cache)

    listing_caches = ListingCaches(app.state.sitemap_cache, app.state.verified_cache)
    hold_sweeper = asyncio.create_task(run_hold_sweeper(app.state.stripe))
    bracket_sweeper = asyncio.create_task(run_bracket_sweeper())
    city_pin_sweeper = asyncio.create_task(run_city_pin_sweeper(listing_caches))

    yield

    for task in (hold_sweeper, bracket_sweeper, city_pin_sweeper):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    await engine.dispose()


app = FastAPI(lifespan=lifespan)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
app.add_exception_handler(DomainError, domain_error_handler)
app.add_middleware(SlowAPIASGIMiddleware)

app.middleware("http")(add_process_time)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://www.usync.gg", "https://usync.gg"],
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(tournaments.router)
app.include_router(healthcheck.router)
app.include_router(events.router)
app.include_router(sitemap.router)
app.include_router(pass_orders.router)
app.include_router(webhooks.router)
app.include_router(users.router)
app.include_router(admin.router)
app.include_router(league_parents.router)
app.include_router(event_claims.router)
app.include_router(claim_review.router)
app.include_router(event_drafts.router)
app.include_router(addresses.router)
app.include_router(teams.router)
app.include_router(brackets.router)
app.include_router(brackets.notifications_router)
app.include_router(wallet.router)
app.include_router(chats.router)
