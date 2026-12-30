import uuid

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile, status
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    AfterCommit,
    LoginClaims,
    get_after_commit,
    get_db,
    get_openai,
    get_readonly_db,
    require_admin,
)
from app.core.limiter import MODERATE, STRICT_IMAGE_UPLOAD, limiter
from app.schemas.event_images import OwnImagesOut
from app.schemas.league_parents import LeagueParentOut, SentLeagueParentForm
from app.services import league_parents
from app.services.event_images import EventImage

# uSync staff only. Everyone else sees League Parents among the leagues (events.py).
router = APIRouter(prefix="/admin/league-parents", tags=["Admin"])


@router.post("", response_model=LeagueParentOut, status_code=status.HTTP_201_CREATED)
@limiter.limit(MODERATE)
async def create_league_parent(
    request: Request,
    response: Response,
    body: SentLeagueParentForm,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> LeagueParentOut:
    """
    Creates a League Parent, live at once. uSync makes its URL from its name. It isn't verified
    unless the form says so. A 422 lists every problem in `errors`, each with the field it's on.
    Audit logged.
    """

    return await league_parents.create_league_parent(claims, body, db, after_commit)


@router.get("/{parent_id}", response_model=LeagueParentOut)
@limiter.limit(MODERATE)
async def get_league_parent(
    request: Request,
    response: Response,
    parent_id: uuid.UUID,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> LeagueParentOut:
    """A League Parent's current values, to edit. GET /admin/events lists them with their ids."""

    return await league_parents.get_league_parent(claims["sub"], parent_id, db)


@router.patch("/{parent_id}", response_model=LeagueParentOut)
@limiter.limit(MODERATE)
async def edit_league_parent(
    request: Request,
    response: Response,
    parent_id: uuid.UUID,
    body: SentLeagueParentForm,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> LeagueParentOut:
    """
    Changes the fields sent and keeps the rest. Its divisions follow a new name. The URL never
    changes, nor does the game while it has divisions. A null clears the SEO text. A 422 is as when
    creating one. Audit logged with the old and new values.
    """

    return await league_parents.edit_league_parent(claims, parent_id, body, db, after_commit)


@router.delete("/{parent_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(MODERATE)
async def delete_league_parent(
    request: Request,
    response: Response,
    parent_id: uuid.UUID,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> None:
    """
    Deletes a League Parent for good. 409 while it has divisions, past and cancelled ones included.
    Audit logged.
    """

    await league_parents.delete_league_parent(claims, parent_id, db, after_commit)


@router.put("/{parent_id}/images/{image}", response_model=OwnImagesOut)
@limiter.limit(STRICT_IMAGE_UPLOAD)
async def upload_league_parent_image(
    request: Request,
    response: Response,
    parent_id: uuid.UUID,
    image: EventImage,
    file: UploadFile = File(...),
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> OwnImagesOut:
    """
    Uploads or replaces a League Parent's Banner or Header Image, as on an event. Its header shows
    even if it isn't verified. Returns both of its own images. Audit logged.
    """

    return await league_parents.upload_image(
        claims, parent_id, image, file, db, openai, after_commit
    )


@router.delete("/{parent_id}/images/{image}", response_model=OwnImagesOut)
@limiter.limit(MODERATE)
async def remove_league_parent_image(
    request: Request,
    response: Response,
    parent_id: uuid.UUID,
    image: EventImage,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> OwnImagesOut:
    """
    Removes the image, so uSync's default shows instead. Returns both of its own images. Audit
    logged.
    """

    return await league_parents.remove_image(claims, parent_id, image, db, after_commit)
