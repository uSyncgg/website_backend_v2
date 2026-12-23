import uuid

from fastapi import APIRouter, Depends, Request, Response
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import LoginClaims, get_db, get_openai, verify_supabase_jwt
from app.core.limiter import LOOSE, MODERATE, limiter
from app.schemas.event_drafts import EventDraftForm, EventDraftOut, PublishedEventOut
from app.services import event_drafts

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


@router.delete("/{draft_id}", status_code=204)
async def deleteEventDraft(
    draft_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> None:
    await event_drafts.delete_draft(claims["sub"], draft_id, db)


@router.post("/{draft_id}/publish", response_model=PublishedEventOut)
@limiter.limit(MODERATE)
async def publishEventDraft(
    request: Request,
    response: Response,
    draft_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
) -> event_drafts.PublishedEventView:
    """
    Turns the draft into a live event with the same id. A 422 lists every problem with the draft,
    each on its field. Whenever it's refused, the draft stays as it was.
    """

    return await event_drafts.publish(claims["sub"], draft_id, db, openai)
