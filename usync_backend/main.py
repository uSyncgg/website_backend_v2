import asyncio
import logging
import os
from contextlib import asynccontextmanager

from cachetools import TTLCache
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from jwt import PyJWKClient
from openai import AsyncOpenAI
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIASGIMiddleware
from stripe import StripeClient
from supabase import acreate_client

from app.core.db import AsyncSessionLocal, engine
from app.core.limiter import limiter, rate_limit_exceeded_handler
from app.core.middleware import add_process_time
from app.routers import (
    admin,
    brackets,
    chats,
    event_claims,
    event_registration,
    events,
    healthcheck,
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
    STRIPE_LIVE_MODE,
    STRIPE_SECRET_KEY,
    STRIPE_SECRET_KEY_VARIABLE,
    STRIPE_WEBHOOK_SECRET,
    STRIPE_WEBHOOK_SECRET_VARIABLE,
)
from app.services.events import populate_verified_events_cache, populate_verified_events_type_cache
from app.services.registration_holds import run_hold_sweeper
from app.services.sitemap import get_sitemap_xml
from app.services.sweeper import run_bracket_sweeper

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


def require_stripe_settings() -> None:
    stripe_settings = {
        STRIPE_SECRET_KEY_VARIABLE: STRIPE_SECRET_KEY,
        STRIPE_WEBHOOK_SECRET_VARIABLE: STRIPE_WEBHOOK_SECRET,
    }
    missing = [name for name, value in stripe_settings.items() if not value or not value.strip()]
    if missing:
        raise RuntimeError(
            f"Missing Stripe settings: {', '.join(missing)} (STRIPE_LIVE_MODE={STRIPE_LIVE_MODE})"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Creating functionality for the lifespan of the backend application in order to know when
    to spin down resources and what to do upon startup.

    ::param app the FastAPI application.
    """

    require_stripe_settings()

    app.state.stripe = StripeClient(STRIPE_SECRET_KEY)
    app.state.sitemap_cache = TTLCache(maxsize=1, ttl=3600)
    app.state.verified_cache = TTLCache(maxsize=len(GAMES) + len(EVENT_TYPES), ttl=3600)
    app.state.jwk_client = PyJWKClient(os.getenv("SUPABASE_JWTK_URL"), cache_keys=True)
    app.state.supabase = await acreate_client(
        os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SECRET_KEY")
    )
    app.state.openai = AsyncOpenAI(
        api_key=os.getenv("OPENAI_SECRET_KEY"), timeout=10.0, max_retries=2
    )

    async with AsyncSessionLocal() as db:
        await get_sitemap_xml(db, app.state.sitemap_cache)
        await populate_verified_events_cache(db, app.state.verified_cache)
        await populate_verified_events_type_cache(db, app.state.verified_cache)

    hold_sweeper = asyncio.create_task(run_hold_sweeper(app.state.stripe))
    bracket_sweeper = asyncio.create_task(run_bracket_sweeper())

    yield

    for task in (hold_sweeper, bracket_sweeper):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    await engine.dispose()


app = FastAPI(lifespan=lifespan)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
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
app.include_router(event_registration.router)
app.include_router(webhooks.router)
app.include_router(users.router)
app.include_router(admin.router)
app.include_router(event_claims.router)
app.include_router(teams.router)
app.include_router(brackets.router)
app.include_router(brackets.notifications_router)
app.include_router(wallet.router)
app.include_router(chats.router)
