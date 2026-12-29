import uuid

from fastapi import APIRouter, Depends, Request, Response
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    LoginClaims,
    SitemapCache,
    get_db,
    get_openai,
    get_sitemap_cache,
    verify_supabase_jwt,
)
from app.core.limiter import LOOSE, MODERATE, STRICT_ADDRESS_SEARCH, limiter
from app.schemas.addresses import AddressPickIn
from app.schemas.event_drafts import EventDraftForm, EventDraftOut, PublishedEventOut
from app.services import event_drafts
from app.services.sitemap import invalidate_sitemap_cache

# Draft Events. A draft is its owner's alone, so anyone else gets a 404. Forms leave out what the
# host hasn't filled in, rather than sending nulls.
router = APIRouter(prefix="/event-drafts", tags=["Draft events"])


@router.post("", response_model=EventDraftOut, response_model_exclude_unset=True, status_code=201)
@limiter.limit(MODERATE)
async def startEventDraft(
    request: Request,
    response: Response,
    body: EventDraftForm | None = None,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_drafts.DraftEventView:
    return await event_drafts.start_draft(claims["sub"], body or EventDraftForm(), db)


@router.get("", response_model=list[EventDraftOut], response_model_exclude_unset=True)
async def listEventDrafts(
    claims: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_db)
) -> list[event_drafts.DraftEventView]:
    return await event_drafts.list_drafts(claims["sub"], db)


@router.get("/{draft_id}", response_model=EventDraftOut, response_model_exclude_unset=True)
async def getEventDraft(
    draft_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_drafts.DraftEventView:
    return await event_drafts.get_draft(claims["sub"], draft_id, db)


@router.patch("/{draft_id}", response_model=EventDraftOut, response_model_exclude_unset=True)
@limiter.limit(LOOSE)
async def saveEventDraft(
    request: Request,
    response: Response,
    draft_id: uuid.UUID,
    body: EventDraftForm,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_drafts.DraftEventView:
    """
    Saves the fields sent and keeps the rest. A null clears its field, and a list replaces the
    whole one saved. Each field is only checked on its own until the draft is published.
    """

    return await event_drafts.save_draft(claims["sub"], draft_id, body, db)


@router.put("/{draft_id}/address", response_model=EventDraftOut, response_model_exclude_unset=True)
@limiter.limit(STRICT_ADDRESS_SEARCH)
async def pickEventDraftAddress(
    request: Request,
    response: Response,
    draft_id: uuid.UUID,
    body: AddressPickIn,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> event_drafts.DraftEventView:
    """
    Saves a LAN's or convention's address with the match the host picked for it. The match is
    looked up again, so its coordinates and timezone never come from the client. A 422 means it
    isn't found any more, and a 503 that the search is down: both leave the draft as it was. Saving
    a different `address` on the draft afterwards clears the match.
    """

    return await event_drafts.pick_address(claims["sub"], draft_id, body, db)


@router.post("/{draft_id}/publish", response_model=PublishedEventOut)
@limiter.limit(MODERATE)
async def publishEventDraft(
    request: Request,
    response: Response,
    draft_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
    sitemap_cache: SitemapCache = Depends(get_sitemap_cache),
) -> event_drafts.PublishedEventView:
    """
    Publishes the draft as an event with the same id, and deletes the draft. A 422 lists every
    problem with the draft in `errors`, each with the field it's on, and leaves the draft as it was.
    """

    published = await event_drafts.publish(claims["sub"], draft_id, db, openai)
    # Otherwise a new listing stays out of the sitemap until its cache expires.
    await invalidate_sitemap_cache(sitemap_cache)
    return published


@router.delete("/{draft_id}", status_code=204)
async def deleteEventDraft(
    draft_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> None:
    await event_drafts.delete_draft(claims["sub"], draft_id, db)
