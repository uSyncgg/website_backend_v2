import logging
import secrets
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import NotRequired, TypedDict

import jwt
from cachetools import TTLCache
from fastapi import BackgroundTasks, Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import AsyncOpenAI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from stripe import StripeClient
from supabase import AsyncClient

from app.core.settings import required_setting
from app.models.admin import AdminAuditLog, Admins
from app.models.host_data import ListedEvent
from app.models.users import UsersParent
from app.schemas.events import LansOut, LeagueParentsOut, LeaguesOut

from .db import AsyncSessionLocal

logger = logging.getLogger(__name__)

bearer_scheme = HTTPBearer()
optional_bearer_scheme = HTTPBearer(auto_error=False)


class LoginClaims(TypedDict):
    """
    The claims uSync uses from a verified Supabase login token.
    """

    sub: str
    email: NotRequired[str]


type SitemapCache = TTLCache[str, bytes]
# { table name: its verified events }
type VerifiedEvents = dict[str, Sequence[ListedEvent | LansOut | LeagueParentsOut | LeaguesOut]]
# By game or table name.
type VerifiedEventsCache = TTLCache[str, VerifiedEvents]


@dataclass(frozen=True)
class ListingCaches:
    """The caches of public pages that list events."""

    sitemap: SitemapCache
    verified: VerifiedEventsCache

    def clear(self) -> None:
        """So a changed event changes in them now, not when they expire."""

        self.sitemap.clear()
        self.verified.clear()


@dataclass(frozen=True)
class AfterCommit:
    """What a service needs for the follow-up work that can only start once its change commits."""

    background_tasks: BackgroundTasks
    stripe: StripeClient
    supabase: AsyncClient
    listing_caches: ListingCaches


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Asyncronous local session that provides access to acquire the database object.
    """

    async with AsyncSessionLocal() as session:
        yield session


async def get_readonly_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Session for admin reads. The transaction is marked READ ONLY, so Postgres rejects any
    INSERT/UPDATE/DELETE run through it, and it is always rolled back.
    """

    async with AsyncSessionLocal() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        try:
            yield session
        finally:
            await session.rollback()


def get_stripe_client(request: Request) -> StripeClient:
    """
    Getter function to get the stripe client via a request.

    ::param request the Request object to access the stripe client

    ::return the Stripe Client
    """

    client: StripeClient = request.app.state.stripe
    return client


def get_sitemap_cache(request: Request) -> SitemapCache:
    """
    Getter function to get the TTL sitemap cache via a request.

    ::param request the Request object to access the TTL sitemap cache

    ::return the TTL sitemap cache
    """

    cache: SitemapCache = request.app.state.sitemap_cache
    return cache


def get_verified_cache(request: Request) -> VerifiedEventsCache:
    """
    Getter function to get the TTL verified events cache via a request.

    ::param request the Request object to access the TTL verified events cache

    ::return the TTL verified events cache
    """

    cache: VerifiedEventsCache = request.app.state.verified_cache
    return cache


def get_supabase(request: Request) -> AsyncClient:
    client: AsyncClient = request.app.state.supabase
    return client


def get_after_commit(
    background_tasks: BackgroundTasks,
    stripe: StripeClient = Depends(get_stripe_client),
    supabase: AsyncClient = Depends(get_supabase),
    sitemap: SitemapCache = Depends(get_sitemap_cache),
    verified: VerifiedEventsCache = Depends(get_verified_cache),
) -> AfterCommit:
    return AfterCommit(background_tasks, stripe, supabase, ListingCaches(sitemap, verified))


def verify_sitemap_token(x_sitemap_token: str = Header(...)) -> None:
    """
    Verify the integrity of the sitemap token provided.

    ::param x_sitemap_token the sitemap token to use in comparison with the current sitemap token
    """

    if not secrets.compare_digest(x_sitemap_token, required_setting("SITEMAP_INVALIDATION_TOKEN")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


def verify_supabase_jwt(
    request: Request, creds: HTTPAuthorizationCredentials = Depends(bearer_scheme)
) -> LoginClaims:
    try:
        signing_key = request.app.state.jwk_client.get_signing_key_from_jwt(creds.credentials)

        token = jwt.decode(
            creds.credentials, signing_key.key, algorithms=["ES256"], audience="authenticated"
        )

        claims: LoginClaims = {"sub": token["sub"]}
        if "email" in token:
            claims["email"] = token["email"]

        request.state.user_id = claims["sub"]

        return claims

    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


def optional_supabase_jwt(
    request: Request, creds: HTTPAuthorizationCredentials | None = Depends(optional_bearer_scheme)
) -> LoginClaims | None:
    """
    Soft version of verify_supabase_jwt for public routes that show more to signed-in users.

    ::param request the Request object to access the JWK client
    ::param creds the bearer credentials, or None when no Authorization header was sent

    ::return the token claims, or None if the token is missing, invalid or expired (treated as anonymous rather than a 401)
    """

    if creds is None:
        return None

    try:
        return verify_supabase_jwt(request, creds)
    except HTTPException:
        return None


def get_openai(request: Request) -> AsyncOpenAI:
    client: AsyncOpenAI = request.app.state.openai
    return client


async def require_admin(
    request: Request,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> LoginClaims:
    """
    Allow only accounts listed in the admins table, and record each allowed request in
    admin_audit_log. Runs on its own read/write session because the admin read routes use
    get_readonly_db, which can't write. The log commits before the route runs, so if it can't
    be written the data isn't returned. Denied requests only go to the application logs:
    anyone can trigger those, so they must not be able to grow a table.

    ::param request the Request object, for the path being read
    ::param claims the verified Supabase token claims
    ::param db a read/write session

    ::return the token claims
    """

    user_id = uuid.UUID(claims["sub"])

    email = await db.scalar(
        select(UsersParent.email)
        .join(Admins, Admins.user_id == UsersParent.id)
        .where(Admins.user_id == user_id)
    )

    if email is None:
        logger.warning("Denied admin access: user=%s path=%s", user_id, request.url.path)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")

    db.add(AdminAuditLog(admin_id=user_id, admin_email=email, action=f"view:{request.url.path}"))
    await db.commit()

    return claims


async def is_money_staff(user_id: str, db: AsyncSession) -> bool:
    """Whether the signed in account is uSync staff with money access."""

    allowed = await db.scalar(
        select(Admins.can_manage_money).where(Admins.user_id == uuid.UUID(user_id))
    )
    return allowed is True


async def require_money_admin(
    claims: LoginClaims = Depends(require_admin), db: AsyncSession = Depends(get_db)
) -> LoginClaims:
    """
    Admins with can_manage_money only: manual wallet credits and debits, and deposit refunds.
    require_admin runs first (and logs the request); being an admin alone isn't enough.

    ::param claims the verified token claims of an admin
    ::param db a read/write session

    ::return the token claims
    """

    if not await is_money_staff(claims["sub"], db):
        logger.warning("Denied money admin access: user=%s", claims["sub"])
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins allowed to manage money can do this.",
        )
    return claims
