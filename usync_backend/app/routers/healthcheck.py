from fastapi import APIRouter

from app.core.limiter import limiter

router = APIRouter(tags=["Healthchecks"])


### NOTE: Need to fix how the healthchecks are done.
@router.get("/health", response_model=None)
@limiter.exempt  # type: ignore[untyped-decorator]  # slowapi ships it without types
async def healthcheck() -> set[str]:
    """
    Healthcheck endpoint for CRON job to keep backend alive.
    """

    return {"status", "ok"}
