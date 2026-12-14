import uuid
from collections.abc import Sequence

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from stripe import StripeClient

from app.core.dependencies import get_db, get_stripe_client
from app.core.limiter import MODERATE, STRICT_FORM_SUBMISSION, STRICT_PAYMENT, limiter
from app.models.pass_orders import EventPassTiers
from app.schemas.pass_orders import (
    EventPassesOut,
    EventSubmissionIn,
    EventSubmissionOut,
    PaymentIntentOut,
    ReceiptOut,
)
from app.services.pass_orders import (
    deposit_form_data,
    get_event_passes,
    get_or_create_payment_intent,
    get_receipt,
)

router = APIRouter(prefix="/pass-orders", tags=["Pass Orders"])


@router.get("/event/{path}/passes", response_model=list[EventPassesOut])
@limiter.limit(MODERATE)
async def passes_by_path(
    request: Request, response: Response, path: str, db: AsyncSession = Depends(get_db)
) -> Sequence[EventPassTiers]:
    """
    GET route to fetch all event passes via the frontend path slug.

    ::param request the Request object used by the rate limiter
    ::param response the Response object the rate limiter writes its headers to
    ::param path the string containing the frontend path slug
    ::param db the Asynchronous Session depending on the local session to acquire the db object

    ::return a list of event passes validated by the EventPassesOut schema
    """

    return await get_event_passes(path, db)


@router.post("/event-form-submission", response_model=EventSubmissionOut)
@limiter.limit(STRICT_FORM_SUBMISSION)
async def submit_event_form(
    request: Request,
    response: Response,
    payload: EventSubmissionIn,
    db: AsyncSession = Depends(get_db),
) -> EventSubmissionOut:
    """
    POST route to submit the pass form, placing a pass order to pay for.

    ::param request the Request object used by the rate limiter
    ::param response the Response object the rate limiter writes its headers to
    ::param payload the frontend payload validated by the EventSubmissionIn schema
    ::param db the Asynchronous Session depending on the local session to acquire the db object

    ::return the pass order validated by the EventSubmissionOut schema
    """

    return await deposit_form_data(payload, db)


@router.post("/{pass_order_id}/payment-intent", response_model=PaymentIntentOut)
@limiter.limit(STRICT_PAYMENT)
async def pass_order_payment_intent(
    request: Request,
    response: Response,
    pass_order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    stripeClient: StripeClient = Depends(get_stripe_client),
) -> PaymentIntentOut:
    """
    POST route to get or create the Stripe PaymentIntent the buyer pays a pass order with.

    ::param request the Request object used by the rate limiter
    ::param response the Response object the rate limiter writes its headers to
    ::param pass_order_id the uuid4 pass order id
    ::param db the Asynchronous Session depending on the local session to acquire the db object
    ::param stripeClient the Stripe Client depending on the local async session

    ::return a payment intent validated by the PaymentIntentOut schema
    """

    return await get_or_create_payment_intent(pass_order_id, db, stripeClient)


@router.get("/{pass_order_id}/receipt", response_model=ReceiptOut)
@limiter.limit(MODERATE)
async def pass_order_receipt(
    request: Request,
    response: Response,
    pass_order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> ReceiptOut:
    """
    GET route to fetch a pass order's receipt.

    ::param request the Request object used by the rate limiter
    ::param response the Response object the rate limiter writes its headers to
    ::param pass_order_id the uuid4 pass order id
    ::param db the Asynchronous Session depending on the local session to acquire the db object

    ::return a receipt validated by the ReceiptOut schema
    """

    return await get_receipt(pass_order_id, db)
