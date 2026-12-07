from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import SitemapCache, get_db, get_sitemap_cache, verify_sitemap_token
from app.core.limiter import limiter
from app.services.sitemap import get_sitemap_xml, invalidate_sitemap_cache

router = APIRouter()


@router.get("/sitemap.xml")
async def get_sitemap(
    db: AsyncSession = Depends(get_db), cache: SitemapCache = Depends(get_sitemap_cache)
) -> Response:
    """
    GET route to fetch the backend generated sitemap.

    ::param db the Asynchronous Session depending on the local session to acquire the db object
    ::param cache the TTL cache depending on the local session
    """

    xml = await get_sitemap_xml(db, cache)

    return Response(content=xml, media_type="application/xml")


@router.post("/sitemap/invalidate", response_model=None)
@limiter.exempt  # type: ignore[untyped-decorator]  # slowapi ships it without types
async def invalidate_sitemap(
    cache: SitemapCache = Depends(get_sitemap_cache), _: None = Depends(verify_sitemap_token)
) -> dict[str, str]:
    """
    POST route to invalidate the sitemap.

    ::param cache the TTL cache depending on the local session
    ::param _ the token verification depending on the local session
    """

    await invalidate_sitemap_cache(cache)

    return {"status": "invalidated"}
