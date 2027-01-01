import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from stripe import PaymentIntent, StripeClient

from app.core.results import affected_rows
from app.models.pass_orders import (
    EventPassTiers,
    PassAnswer,
    PassField,
    PassOrders,
    PassPools,
)
from app.schemas.pass_orders import (
    EventSubmissionIn,
    EventSubmissionOut,
    PaymentIntentOut,
    ReceiptOut,
)
from app.services import PLATFORM_FEE_PERCENT, STRIPE_CURRENCY, STRIPE_PAYMENT_METHOD_TYPES
from app.services import event_lifecycle as lifecycle
from app.services.email import send_host_confirmation, send_receipt_email
from app.services.event_lifecycle import PassSales
from app.services.listed_lans import listed_lan, listed_lan_at
from app.services.pass_holds import RELEASED_STATUSES, UNPAID_HOLD_STATUSES, hold_expired

logger = logging.getLogger(__name__)


async def get_event_passes(path: str, db: AsyncSession) -> Sequence[EventPassTiers]:
    """
    Asynchronous function to get the event passes based on the input path.

    ::param path the string containing the path to lookup
    ::param db the Asynchronous database Session

    ::return the event's active passes that are on sale
    """

    lan = await listed_lan_at(path, db)

    if lan is None:
        raise HTTPException(status_code=404, detail=f"LAN event not found: /{path}")

    return await tiers_on_sale(lan.event_id, db)


async def tiers_on_sale(event_id: uuid.UUID, db: AsyncSession) -> list[EventPassTiers]:
    """
    The pass tiers a listed LAN's pass page shows, with their shared pass capacities loaded.
    Sold-out ones are included, as the page says they're sold out.
    """

    pass_stmt = (
        select(EventPassTiers)
        .options(selectinload(EventPassTiers.pool))
        .where(EventPassTiers.event_id == event_id, EventPassTiers.is_active.is_(True))
    )
    tiers = await db.scalars(pass_stmt)
    sales = await lifecycle.pass_sales(event_id, db)

    return [tier for tier in tiers if sales.on_sale(needs_team=tier.requires_team)]


def craft_pass_order(payload: EventSubmissionIn, lan_pass: EventPassTiers) -> PassOrders:
    """
    Craft the pass order object to be deposited.

    ::param payload the form event submission from the frontend validated by EventSubmissionIn
    ::param lan_pass the lan pass fetched and validated by EventPassTiers

    ::return a pass order object validated by the PassOrders schema
    """

    fee = (lan_pass.price_cents * PLATFORM_FEE_PERCENT + 50) // 100
    total = fee + lan_pass.price_cents

    pass_order = PassOrders(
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
        custom_fields={
            key: answer for key, answer in payload.custom_fields.items() if answer is not None
        },
        org_twitter=payload.org_twitter,
    )

    return pass_order


async def deposit_pass_order(pass_order: PassOrders, db: AsyncSession) -> PassOrders:
    """
    Asynchronous function to deposit the pass order into the database.

    ::param pass_order the pass order object that was crafted and validated by the PassOrders schema
    ::param db the Asynchronous database Session

    ::return the pass order initially passed in
    """

    db.add(pass_order)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        if "uq_registrations_event_team_name" in str(e.orig):
            raise HTTPException(status_code=409, detail="Team name already taken for this event")
        if "uq_registrations_individual_contact" in str(e.orig):
            raise HTTPException(
                status_code=409, detail="You already have a pass order for this pass"
            )
        raise

    await db.refresh(pass_order)

    return pass_order


async def check_and_claim(pass_order: PassOrders, db: AsyncSession) -> None:
    """
    Asynchronous function to check if any passes are left and claim one if so.

    ::param pass_order the pass order object crafted and validated by the PassOrders schema
    ::param db the Asynchronous database Session
    """

    claim_stmt = (
        update(EventPassTiers)
        .where(
            EventPassTiers.id == pass_order.pass_tier_id,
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


def validate_form_fields(
    form_fields: list[PassField], custom_fields: Mapping[str, PassAnswer | None]
) -> None:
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

    # Locked until the order is stored, so a cancel at the same moment either stops the order or
    # finds it.
    sales = await lifecycle.pass_sales(lan_pass.event_id, db, lock=True)
    sales.require_on_sale(needs_team=lan_pass.requires_team)

    validate_form_fields(lan_pass.form_fields, payload.custom_fields)

    if lan_pass.requires_team and not payload.team_name:
        raise HTTPException(status_code=400, detail="This pass requires a team name")

    if not lan_pass.requires_team and payload.team_name:
        raise HTTPException(status_code=400, detail="This pass does not support a team name")

    pass_order = craft_pass_order(payload, lan_pass)

    await check_and_claim(pass_order, db)

    pass_order = await deposit_pass_order(pass_order, db)

    return EventSubmissionOut(
        pass_order_id=pass_order.id, total_snapshot_cents=pass_order.total_snapshot_cents
    )


def _payment_intent_out(intent: PaymentIntent, pass_order: PassOrders) -> PaymentIntentOut:
    # Stripe types it as optional, but sends it on every request made with our secret key.
    if intent.client_secret is None:
        raise RuntimeError(f"Stripe sent no client secret for PaymentIntent {intent.id}")

    return PaymentIntentOut(
        client_secret=intent.client_secret, total_snapshot_cents=pass_order.total_snapshot_cents
    )


async def _existing_payment_intent(
    pass_order: PassOrders, stripeClient: StripeClient
) -> PaymentIntent | None:
    if pass_order.stripe_payment_intent_id is None:
        return None

    # Refused whatever Stripe says, so don't ask.
    if pass_order.payment_status == "paid" or pass_order.payment_status in RELEASED_STATUSES:
        return None

    return await stripeClient.v1.payment_intents.retrieve_async(pass_order.stripe_payment_intent_id)


def _refuse_if_not_payable(
    pass_order: PassOrders, existing: PaymentIntent | None, sales: PassSales, needs_team: bool
) -> None:
    if pass_order.payment_status == "paid":
        raise HTTPException(status_code=409, detail="Pass order already paid")

    # Before the hold's age: a buyer whose webhook is late has paid, so must not be told to order again.
    if existing is not None and existing.status in ("succeeded", "processing"):
        raise HTTPException(
            status_code=409,
            detail="We're already processing your payment. Your receipt will be emailed to you.",
        )

    # After those, so a buyer whose payment is going through hears that, not that sales are over. Before
    # the hold, as there's no ordering again once sales are over.
    sales.require_on_sale(needs_team=needs_team)

    canceled = existing is not None and existing.status == "canceled"
    if canceled or hold_expired(pass_order):
        raise HTTPException(
            status_code=410, detail="Your pass hold expired. Please order the pass again."
        )


async def _create_payment_intent(
    pass_order: PassOrders, stripeClient: StripeClient
) -> PaymentIntent:
    return await stripeClient.v1.payment_intents.create_async(
        {
            "amount": pass_order.total_snapshot_cents,
            "currency": STRIPE_CURRENCY,
            "payment_method_types": STRIPE_PAYMENT_METHOD_TYPES,
            "description": f"Payment for {pass_order.contact_email}",
            "metadata": {
                "pass_order_id": str(pass_order.id),
                "event_id": str(pass_order.event_id),
            },
        },
        # Overlapping requests send the same key, so Stripe gives them the same PaymentIntent. It refuses
        # a create while another with the same key is unfinished; retrying gets its result.
        {"idempotency_key": f"pass-order-{pass_order.id}", "max_network_retries": 2},
    )


async def _save_payment_intent(
    pass_order: PassOrders, intent: PaymentIntent, db: AsyncSession
) -> bool:
    # Conditional because the order can be released or paid while Stripe creates the PaymentIntent.
    stmt = (
        update(PassOrders)
        .where(
            PassOrders.id == pass_order.id,
            PassOrders.payment_status.in_(UNPAID_HOLD_STATUSES),
        )
        .values(stripe_payment_intent_id=intent.id)
    )
    result = await db.execute(stmt)
    await db.commit()
    return affected_rows(result) == 1


async def get_or_create_payment_intent(
    pass_order_id: uuid.UUID, db: AsyncSession, stripeClient: StripeClient
) -> PaymentIntentOut:
    """
    Asynchronous function to get or create the Stripe Payment Intent object.

    ::param pass_order_id the uuid4 containing the pass order id
    ::param db the Asynchronous database Session
    ::param stripeClient the StripeClient to interface with Stripe

    ::return the payment intent information validated by the PaymentIntentOut schema
    """

    stmt = select(PassOrders).where(PassOrders.id == pass_order_id)
    result = await db.execute(stmt)
    pass_order = result.scalars().first()

    if pass_order is None:
        raise HTTPException(status_code=404, detail="Pass order not found")

    existing = await _existing_payment_intent(pass_order, stripeClient)
    tier = await db.get_one(EventPassTiers, pass_order.pass_tier_id)
    sales = await lifecycle.pass_sales(pass_order.event_id, db)
    _refuse_if_not_payable(pass_order, existing, sales, tier.requires_team)

    if existing is not None:
        return _payment_intent_out(existing, pass_order)

    intent = await _create_payment_intent(pass_order, stripeClient)
    # Again, locked until the PaymentIntent is saved: a cancel while Stripe created it can't find it
    # to cancel, so the buyer mustn't get it.
    sales = await lifecycle.pass_sales(pass_order.event_id, db, lock=True)
    sales.require_on_sale(needs_team=tier.requires_team)
    if not await _save_payment_intent(pass_order, intent, db):
        await db.refresh(pass_order)
        _refuse_if_not_payable(pass_order, None, sales, tier.requires_team)
        raise RuntimeError(f"Couldn't save PaymentIntent {intent.id} on {pass_order.id}")

    return _payment_intent_out(intent, pass_order)


async def check_and_send(pass_order: PassOrders, db: AsyncSession, event_name: str | None) -> None:
    """
    Asynchronous function to check if a payment was paid and that no email has been sent and then send the receipt email.

    ::param pass_order the pass order validated by the PassOrders schema
    ::param db the Asynchronous database Session
    ::param event_name the string containing the event name
    """

    if pass_order.payment_status != "paid":
        return

    claim_stmt = (
        update(PassOrders)
        .where(
            PassOrders.id == pass_order.id,
            PassOrders.receipt_email_sent_at.is_(None),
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

    pass_order.receipt_email_sent_at = datetime.now(UTC)

    await send_receipt_email(
        to=pass_order.contact_email,
        total_snapshot_cents=pass_order.total_snapshot_cents,
        event_name=event_name,
        id=pass_order.id,
    )

    return


async def host_confirmation(
    event_pass: EventPassTiers,
    event_name: str | None,
    pass_order: PassOrders,
    db: AsyncSession,
) -> None:
    """
    Asynchronous function to check if a buyer paid and if a confirmation hasn't been sent and send a confirmation email to the host.

    ::param event_pass the event pass tiers object validated by the EventPassTiers schema
    ::param event_name the string containing the event name
    ::param pass_order the pass order object validated by PassOrders
    ::param db the Asynchronous database Session
    """

    if pass_order.payment_status != "paid":
        return

    claim_stmt = (
        update(PassOrders)
        .where(
            PassOrders.id == pass_order.id,
            PassOrders.host_confirmation_sent_at.is_(None),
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

    pass_order.host_confirmation_sent_at = datetime.now(UTC)

    await send_host_confirmation(pass_order, event_pass, event_name)

    return


async def get_pass_event_helper(
    pass_order: PassOrders, db: AsyncSession
) -> tuple[EventPassTiers, str | None]:
    """
    Asynchronous function to fetch the event pass and event name based on the pass order.

    ::param pass_order the pass order fetched prior
    ::param db the Asynchronous database Session

    ::return a tuple containing a valid event pass tier verified from the schema and either a string or None depending on the result
    """

    pass_stmt = select(EventPassTiers).where(EventPassTiers.id == pass_order.pass_tier_id)
    result = await db.execute(pass_stmt)
    event_pass = result.scalars().first()

    if event_pass is None:
        raise HTTPException(status_code=404, detail="Event Pass not found")

    lan = await listed_lan(pass_order.event_id, db)

    return event_pass, None if lan is None else lan.event.name


async def _event_path(pass_order: PassOrders, db: AsyncSession) -> str | None:
    lan = await listed_lan(pass_order.event_id, db)
    return None if lan is None else lan.event.path


async def get_receipt(pass_order_id: uuid.UUID, db: AsyncSession) -> ReceiptOut:
    """
    Asynchronous function to get the receipt information and call the automatic email functions.

    ::param pass_order_id the uuid4 representing the pass order id
    ::param db the Asynchronous database Session

    ::return a receipt validated by the ReceiptOut schema
    """

    stmt = select(PassOrders).where(PassOrders.id == pass_order_id)
    result = await db.execute(stmt)
    pass_order = result.scalars().first()

    if pass_order is None:
        raise HTTPException(status_code=404, detail="Pass order not found")

    event_pass, event_name = await get_pass_event_helper(pass_order, db)
    event_path = await _event_path(pass_order, db)

    try:
        await check_and_send(pass_order, db, event_name)
    except Exception:
        logger.exception("Failed to send receipt email for pass order %s", pass_order.id)

    try:
        await host_confirmation(event_pass, event_name, pass_order, db)
    except Exception:
        logger.exception(f"Failed to send host confirmation email {event_pass.id}")

    return ReceiptOut(
        payment_status=pass_order.payment_status,
        price_snapshot_cents=pass_order.price_snapshot_cents,
        fee_snapshot_cents=pass_order.fee_snapshot_cents,
        total_snapshot_cents=pass_order.total_snapshot_cents,
        team_name=pass_order.team_name,
        contact_username=pass_order.contact_username,
        contact_email=pass_order.contact_email,
        org_twitter=pass_order.org_twitter or "N/A",
        player_info=pass_order.player_info,
        custom_fields=pass_order.custom_fields,
        event_path=event_path,
    )
