import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from stripe import PaymentIntent, StripeClient

from app.core.results import affected_rows
from app.models.event_registration import (
    EventPassTiers,
    EventRegistrations,
    PassField,
    PassPools,
)
from app.models.host_data import LanEvents
from app.schemas.event_registration import (
    EventSubmissionIn,
    EventSubmissionOut,
    PaymentIntentOut,
    ReceiptOut,
)
from app.services import PLATFORM_FEE_PERCENT, STRIPE_CURRENCY, STRIPE_PAYMENT_METHOD_TYPES
from app.services.email import send_host_confirmation, send_receipt_email
from app.services.registration_holds import RELEASED_STATUSES, UNPAID_HOLD_STATUSES, hold_expired

logger = logging.getLogger(__name__)


async def get_event_passes(path: str, db: AsyncSession) -> Sequence[EventPassTiers]:
    """
    Asynchronous function to get the event passes based on the input path.

    ::param path the string containing the path to lookup
    ::param db the Asynchronous database Session

    ::return the event's active passes
    """

    path = f"/{path}"

    lan_stmt = select(LanEvents).where(LanEvents.status != "pending", LanEvents.path == path)
    lan_result = await db.execute(lan_stmt)
    lan = lan_result.scalars().first()

    if lan is None:
        raise HTTPException(status_code=404, detail=f"LAN event not found: {path}")

    pass_stmt = (
        select(EventPassTiers)
        .options(selectinload(EventPassTiers.pool))
        .where(EventPassTiers.event_id == lan.event_id, EventPassTiers.is_active.is_(True))
    )
    pass_results = await db.execute(pass_stmt)

    return pass_results.scalars().all()


def craft_registration(payload: EventSubmissionIn, lan_pass: EventPassTiers) -> EventRegistrations:
    """
    Craft the registration object to be deposited.

    ::param payload the form event submission from the frontend validated by EventSubmissionIn
    ::param lan_pass the lan pass fetched and validated by EventPassTiers

    ::return an event registration object validated by the EventRegistrations schema
    """

    fee = (lan_pass.price_cents * PLATFORM_FEE_PERCENT + 50) // 100
    total = fee + lan_pass.price_cents

    registration = EventRegistrations(
        event_id=lan_pass.event_id,
        pass_tier_id=payload.pass_tier_id,
        team_name=payload.team_name,
        team_name_normalized=payload.team_name.strip().lower() if payload.team_name else None,
        contact_username=payload.contact_username,
        contact_email=payload.contact_email,
        player_info=payload.player_info,
        price_snapshot_cents=lan_pass.price_cents,
        fee_snapshot_cents=fee,
        total_snapshot_cents=total,
        custom_fields=payload.custom_fields,
        org_twitter=payload.org_twitter,
    )

    return registration


async def deposit_registration(
    registration: EventRegistrations, db: AsyncSession
) -> EventRegistrations:
    """
    Asynchronous function to deposit the registration into the database.

    ::param registration the registration object that was crafted and validated by the EventRegistrations schema
    ::param db the Asynchronous database Session

    ::return the event registration initially passed in
    """

    db.add(registration)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        if "uq_registrations_event_team_name" in str(e.orig):
            raise HTTPException(status_code=409, detail="Team name already taken for this event")
        if "uq_registrations_individual_contact" in str(e.orig):
            raise HTTPException(status_code=409, detail="Already registered for this pass")
        raise

    await db.refresh(registration)

    return registration


async def check_and_claim(registration: EventRegistrations, db: AsyncSession) -> None:
    """
    Asynchronous function to check if any passes are left and claim one if so.

    ::param registration the registration object crafted and validated by the EventRegistrations schema
    ::param db the Asynchronous database Session
    """

    claim_stmt = (
        update(EventPassTiers)
        .where(
            EventPassTiers.id == registration.pass_tier_id,
            (EventPassTiers.capacity.is_(None))
            | (EventPassTiers.sold_count < EventPassTiers.capacity),
        )
        .values(sold_count=EventPassTiers.sold_count + 1)
        .returning(EventPassTiers.pool_id)
    )
    claimed_tier = (await db.execute(claim_stmt)).one_or_none()

    if claimed_tier is None:
        raise HTTPException(status_code=409, detail="This pass is sold out")

    pool_id = claimed_tier.pool_id
    if pool_id is None:
        return

    # Same atomic pattern on the shared pool row. Always tier first, then pool, so concurrent
    # claims lock rows in the same order and can't deadlock. If the pool is full we raise and the
    # session rolls back, which also undoes the tier increment above.
    pool_stmt = (
        update(PassPools)
        .where(PassPools.id == pool_id, PassPools.sold_count < PassPools.capacity)
        .values(sold_count=PassPools.sold_count + 1)
        .returning(PassPools.id)
    )
    if (await db.execute(pool_stmt)).scalar_one_or_none() is None:
        await db.rollback()
        raise HTTPException(status_code=409, detail="This pass is sold out")

    return


def validate_form_fields(form_fields: list[PassField], custom_fields: dict[str, Any]) -> None:
    """
    Form field validation function ensuring all form fields are provided.

    ::param form_fields the list of dictionaries containing the form fields collected
    ::param custom_fields the dictionary containing the custom field information collected
    """

    for field in form_fields:
        key = field["key"]
        answer = custom_fields.get(key)
        if _is_blank(answer):
            if field.get("required"):
                raise HTTPException(status_code=400, detail=f"Missing required field: {key}")
        elif field.get("type") == "email" and not (isinstance(answer, str) and "@" in answer):
            raise HTTPException(status_code=400, detail=f"Invalid email for field: {key}")


def _is_blank(answer: object) -> bool:
    # False is an unticked checkbox.
    return answer is None or answer is False or (isinstance(answer, str) and not answer.strip())


async def deposit_form_data(payload: EventSubmissionIn, db: AsyncSession) -> EventSubmissionOut:
    """
    Asynchronous function to deposit the form data in the DB.

    ::param payload the event submission payload sent from the frontend and validated by the EventSubmissionIn schema
    ::param db the Asynchronous database Session

    ::return the event submission out object validated by the EventSubmissionOut schema
    """

    pass_stmt = select(EventPassTiers).where(
        EventPassTiers.id == payload.pass_tier_id, EventPassTiers.is_active.is_(True)
    )

    pass_result = await db.execute(pass_stmt)
    lan_pass = pass_result.scalars().first()

    if lan_pass is None:
        raise HTTPException(status_code=404, detail=f"Event ID Not Found: {payload.pass_tier_id}")

    validate_form_fields(lan_pass.form_fields, payload.custom_fields)

    if lan_pass.requires_team and not payload.team_name:
        raise HTTPException(status_code=400, detail="This pass requires a team name")

    if not lan_pass.requires_team and payload.team_name:
        raise HTTPException(status_code=400, detail="This pass does not support a team name")

    registration = craft_registration(payload, lan_pass)

    await check_and_claim(registration, db)

    registration = await deposit_registration(registration, db)

    return EventSubmissionOut(
        registration_id=registration.id, total_snapshot_cents=registration.total_snapshot_cents
    )


def _payment_intent_out(
    intent: PaymentIntent, registration: EventRegistrations
) -> PaymentIntentOut:
    # Stripe types it as optional, but sends it on every request made with our secret key.
    if intent.client_secret is None:
        raise RuntimeError(f"Stripe sent no client secret for PaymentIntent {intent.id}")

    return PaymentIntentOut(
        client_secret=intent.client_secret, total_snapshot_cents=registration.total_snapshot_cents
    )


async def _existing_payment_intent(
    registration: EventRegistrations, stripeClient: StripeClient
) -> PaymentIntent | None:
    if registration.stripe_payment_intent_id is None:
        return None

    # Refused whatever Stripe says, so don't ask.
    if registration.payment_status == "paid" or registration.payment_status in RELEASED_STATUSES:
        return None

    return await stripeClient.v1.payment_intents.retrieve_async(
        registration.stripe_payment_intent_id
    )


def _refuse_if_not_payable(
    registration: EventRegistrations, existing: PaymentIntent | None
) -> None:
    if registration.payment_status == "paid":
        raise HTTPException(status_code=409, detail="Registration already paid")

    # Before the hold's age: a buyer whose webhook is late has paid, so must not be told to register again.
    if existing is not None and existing.status in ("succeeded", "processing"):
        raise HTTPException(
            status_code=409,
            detail="We're already processing your payment. Your receipt will be emailed to you.",
        )

    canceled = existing is not None and existing.status == "canceled"
    if canceled or hold_expired(registration):
        raise HTTPException(
            status_code=410, detail="Your reservation expired. Please register again."
        )


async def _create_payment_intent(
    registration: EventRegistrations, stripeClient: StripeClient
) -> PaymentIntent:
    return await stripeClient.v1.payment_intents.create_async(
        {
            "amount": registration.total_snapshot_cents,
            "currency": STRIPE_CURRENCY,
            "payment_method_types": STRIPE_PAYMENT_METHOD_TYPES,
            "description": f"Payment for {registration.contact_email}",
            "metadata": {
                "registration_id": str(registration.id),
                "event_id": str(registration.event_id),
            },
        },
        # Overlapping requests send the same key, so Stripe gives them the same PaymentIntent. It refuses
        # a create while another with the same key is unfinished; retrying gets its result.
        {"idempotency_key": f"pass-order-{registration.id}", "max_network_retries": 2},
    )


async def _save_payment_intent(
    registration: EventRegistrations, intent: PaymentIntent, db: AsyncSession
) -> bool:
    # Conditional because the order can be released or paid while Stripe creates the PaymentIntent.
    stmt = (
        update(EventRegistrations)
        .where(
            EventRegistrations.id == registration.id,
            EventRegistrations.payment_status.in_(UNPAID_HOLD_STATUSES),
        )
        .values(stripe_payment_intent_id=intent.id)
    )
    result = await db.execute(stmt)
    await db.commit()
    return affected_rows(result) == 1


async def get_or_create_payment_intent(
    registration_id: uuid.UUID, db: AsyncSession, stripeClient: StripeClient
) -> PaymentIntentOut:
    """
    Asynchronous function to get or create the Stripe Payment Intent object.

    ::param registration_id the uuid4 containing the registration id
    ::param db the Asynchronous database Session
    ::param stripeClient the StripeClient to interface with Stripe

    ::return the payment intent information validated by the PaymentIntentOut schema
    """

    stmt = select(EventRegistrations).where(EventRegistrations.id == registration_id)
    result = await db.execute(stmt)
    registration = result.scalars().first()

    if registration is None:
        raise HTTPException(status_code=404, detail="Registration not found")

    existing = await _existing_payment_intent(registration, stripeClient)
    _refuse_if_not_payable(registration, existing)

    if existing is not None:
        return _payment_intent_out(existing, registration)

    intent = await _create_payment_intent(registration, stripeClient)
    if not await _save_payment_intent(registration, intent, db):
        await db.refresh(registration)
        _refuse_if_not_payable(registration, None)
        raise RuntimeError(f"Couldn't save PaymentIntent {intent.id} on {registration.id}")

    return _payment_intent_out(intent, registration)


async def check_and_send(
    registration: EventRegistrations, db: AsyncSession, event_name: str | None
) -> None:
    """
    Asynchronous function to check if a payment was paid and that no email has been sent and then send the receipt email.

    ::param registration the event registration validated by the EventRegistrations schema
    ::param db the Asynchronous database Session
    ::param event_name the string containing the event name
    """

    if registration.payment_status != "paid":
        return

    claim_stmt = (
        update(EventRegistrations)
        .where(
            EventRegistrations.id == registration.id,
            EventRegistrations.receipt_email_sent_at.is_(None),
        )
        .values(receipt_email_sent_at=datetime.now(UTC))
    )

    try:
        result = await db.execute(claim_stmt)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Error claiming receipt email send")
        return

    if affected_rows(result) == 0:
        return

    registration.receipt_email_sent_at = datetime.now(UTC)

    await send_receipt_email(
        to=registration.contact_email,
        total_snapshot_cents=registration.total_snapshot_cents,
        event_name=event_name,
        id=registration.id,
    )

    return


async def host_confirmation(
    event_pass: EventPassTiers,
    event_name: str | None,
    registration: EventRegistrations,
    db: AsyncSession,
) -> None:
    """
    Asynchronous function to check if a buyer paid and if a confirmation hasn't been sent and send a confirmation email to the host.

    ::param event_pass the event pass tiers object validated by the EventPassTiers schema
    ::param event_name the string containing the event name
    ::param registration the event registration object validated by EventRegistrations
    ::param db the Asynchronous database Session
    """

    if registration.payment_status != "paid":
        return

    claim_stmt = (
        update(EventRegistrations)
        .where(
            EventRegistrations.id == registration.id,
            EventRegistrations.host_confirmation_sent_at.is_(None),
        )
        .values(host_confirmation_sent_at=datetime.now(UTC))
    )

    try:
        result = await db.execute(claim_stmt)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Error claiming host confirmation email send")
        return

    if affected_rows(result) == 0:
        return

    registration.host_confirmation_sent_at = datetime.now(UTC)

    await send_host_confirmation(
        to=event_pass.host_email,
        event_name=event_name,
        player_info=registration.player_info,
        custom_fields=registration.custom_fields,
        pass_snapshot_cents=registration.price_snapshot_cents,
        display_name=(registration.contact_username or "").strip() or registration.contact_email,
        pass_name=event_pass.tier_name,
    )

    return


async def get_pass_event_helper(
    registration: EventRegistrations, db: AsyncSession
) -> tuple[EventPassTiers, str | None]:
    """
    Asynchronous function to fetch the event pass and event name based on the registration.

    ::param registration the event registration fetched prior
    ::param db the Asynchronous database Session

    ::return a tuple containing a valid event pass tier verified from the schema and either a string or None depending on the result
    """

    pass_stmt = select(EventPassTiers).where(EventPassTiers.id == registration.pass_tier_id)
    result = await db.execute(pass_stmt)
    event_pass = result.scalars().first()

    if event_pass is None:
        raise HTTPException(status_code=404, detail="Event Pass not found")

    event_stmt = select(LanEvents.name).where(LanEvents.event_id == registration.event_id)
    event_name = (await db.execute(event_stmt)).scalars().first()

    return event_pass, event_name


async def _event_path(registration: EventRegistrations, db: AsyncSession) -> str | None:
    # A pending LAN has no public passes page to link to.
    stmt = select(LanEvents.path).where(
        LanEvents.event_id == registration.event_id, LanEvents.status != "pending"
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_receipt(registration_id: uuid.UUID, db: AsyncSession) -> ReceiptOut:
    """
    Asynchronous function to get the receipt information and call the automatic email functions.

    ::param registration_id the uuid4 representing the registration id
    ::param db the Asynchronous database Session

    ::return a receipt validated by the ReceiptOut schema
    """

    stmt = select(EventRegistrations).where(EventRegistrations.id == registration_id)
    result = await db.execute(stmt)
    registration = result.scalars().first()

    if registration is None:
        raise HTTPException(status_code=404, detail="Registration not found")

    event_pass, event_name = await get_pass_event_helper(registration, db)
    event_path = await _event_path(registration, db)

    try:
        await check_and_send(registration, db, event_name)
    except Exception:
        logger.exception("Failed to send receipt email for registration %s", registration.id)

    try:
        await host_confirmation(event_pass, event_name, registration, db)
    except Exception:
        logger.exception(f"Failed to send host confirmation email {event_pass.id}")

    return ReceiptOut(
        payment_status=registration.payment_status,
        price_snapshot_cents=registration.price_snapshot_cents,
        fee_snapshot_cents=registration.fee_snapshot_cents,
        total_snapshot_cents=registration.total_snapshot_cents,
        team_name=registration.team_name,
        contact_username=registration.contact_username,
        contact_email=registration.contact_email,
        org_twitter=registration.org_twitter or "N/A",
        player_info=registration.player_info,
        custom_fields=registration.custom_fields,
        event_path=event_path,
    )
