import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import stripe
from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from stripe import StripeClient

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from app.models.pass_orders import EventPassTiers, PassOrders, PassPools
from app.services import HOLD_SWEEP_INTERVAL_SECONDS, PASS_HOLD_MINUTES
from app.services import event_lifecycle as lifecycle

logger = logging.getLogger(__name__)

# Statuses that still hold a slot but have not paid. "payment_failed" is included because Stripe
# lets the buyer retry on the same PaymentIntent, so a failed attempt is not final on its own.
UNPAID_HOLD_STATUSES = ("pending", "payment_failed")
SLOT_HOLDING_STATUSES = (*UNPAID_HOLD_STATUSES, "paid")
# Statuses whose slot was given back because the buyer didn't pay in time, or the event was cancelled.
RELEASED_UNPAID_STATUSES = ("expired", "canceled")
# Statuses whose slot has been given back. Must match the unique indexes on event_registrations.
RELEASED_STATUSES = (*RELEASED_UNPAID_STATUSES, "refunded")
SWEEP_BATCH_SIZE = 50


def hold_expired(pass_order: PassOrders) -> bool:
    """
    Whether a pass order's hold on its pass slot is gone (released, or past the hold window).

    ::param pass_order the pass order to check

    ::return True if the pass order is no longer allowed to pay
    """

    if pass_order.payment_status in RELEASED_STATUSES:
        return True

    # created_at is a naive UTC timestamp (server default now() on a UTC database).
    age = datetime.now(UTC).replace(tzinfo=None) - pass_order.created_at
    return pass_order.payment_status in UNPAID_HOLD_STATUSES and age > timedelta(
        minutes=PASS_HOLD_MINUTES
    )


def pass_hold_start() -> ColumnElement[datetime]:
    """
    hold_expired's window in SQL: unpaid pass orders created before this have lost their slot.
    """

    return func.timezone("utc", func.now()) - timedelta(minutes=PASS_HOLD_MINUTES)


def inside_pass_hold() -> ColumnElement[bool]:
    """
    SQL for "an unpaid pass order still holding its slot", the opposite of hold_expired for unpaid
    pass orders.
    """

    return and_(
        PassOrders.payment_status.in_(UNPAID_HOLD_STATUSES),
        PassOrders.created_at >= pass_hold_start(),
    )


def ever_paid() -> ColumnElement[bool]:
    """
    SQL for a pass order that was ever paid, even if refunded since. The status counts as well as
    the date, because a refund's webhook can arrive before the payment's and leave no date.
    """

    return or_(PassOrders.paid_at.is_not(None), PassOrders.payment_status.in_(("paid", "refunded")))


def owed_a_refund() -> ColumnElement[bool]:
    """
    SQL for a pass order that staff have to refund once its event is cancelled: paid, and not
    refunded or charged back since. A late payment on a released order isn't one: staff are emailed
    about it when it lands.
    """

    return PassOrders.payment_status == "paid"


async def lock_orders(event_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Locks the event's pass orders until the transaction ends, so none is paid or released meanwhile.
    Lock the event first, so none is added either.
    """

    await db.execute(
        select(PassOrders.id)
        .where(PassOrders.event_id == event_id)
        .order_by(PassOrders.id)
        .with_for_update()
    )


async def has_unreleased_order(event_id: uuid.UUID, db: AsyncSession) -> bool:
    """
    Whether an unpaid pass order of the event still has its hold. Not by its age: an old one's
    Stripe payment can still go through until it's released.
    """

    found = await db.scalar(
        select(PassOrders.id)
        .where(PassOrders.event_id == event_id)
        .where(PassOrders.payment_status.in_(UNPAID_HOLD_STATUSES))
        .limit(1)
    )
    return found is not None


async def has_passes(event_id: uuid.UUID, db: AsyncSession) -> bool:
    """Whether the event has any pass tier, on sale or not, or any pass order, paid or not."""

    tier = select(EventPassTiers.id).where(EventPassTiers.event_id == event_id)
    order = select(PassOrders.id).where(PassOrders.event_id == event_id)
    return (await db.scalars(select(or_(tier.exists(), order.exists())))).one()


async def release_pass_order(
    pass_order_id: uuid.UUID,
    new_status: str,
    db: AsyncSession,
    expected_payment_intent_id: str | None = None,
    check_payment_intent: bool = False,
    from_statuses: tuple[str, ...] = UNPAID_HOLD_STATUSES,
) -> bool:
    """
    Asynchronous function to give a pass order's slot back to its tier and pool.

    Safe to call more than once: the status change only matches a pass order still in one of
    from_statuses, so a second call (or a duplicate webhook) matches nothing and decrements nothing.

    ::param pass_order_id the pass order to release
    ::param new_status the final status to record ("expired", "canceled" or "refunded")
    ::param db the Asynchronous database Session
    ::param expected_payment_intent_id the PaymentIntent the caller saw (and canceled) before releasing
    ::param check_payment_intent when True, skip the release if the pass order's PaymentIntent changed
        since the caller looked, because the new one hasn't been canceled
    ::param from_statuses the statuses allowed to be released (unpaid by default; refunds add "paid")

    ::return True if this call released the slot
    """

    conditions = [
        PassOrders.id == pass_order_id,
        PassOrders.payment_status.in_(from_statuses),
    ]
    if check_payment_intent:
        conditions.append(
            PassOrders.stripe_payment_intent_id.is_not_distinct_from(expected_payment_intent_id)
        )

    status_stmt = (
        update(PassOrders)
        .where(*conditions)
        .values(payment_status=new_status)
        .returning(PassOrders.pass_tier_id)
    )
    pass_tier_id = (await db.execute(status_stmt)).scalar_one_or_none()

    if pass_tier_id is None:
        await db.rollback()
        return False

    # Tier first, then pool: the same lock order as check_and_claim, so the two can't deadlock.
    tier_stmt = (
        update(EventPassTiers)
        .where(EventPassTiers.id == pass_tier_id, EventPassTiers.sold_count > 0)
        .values(sold_count=EventPassTiers.sold_count - 1)
        .returning(EventPassTiers.pool_id)
    )
    tier_row = (await db.execute(tier_stmt)).one_or_none()

    if tier_row is None:
        logger.error(
            "Releasing pass order %s: tier %s sold_count already 0", pass_order_id, pass_tier_id
        )
        pool_id = (
            await db.execute(
                select(EventPassTiers.pool_id).where(EventPassTiers.id == pass_tier_id)
            )
        ).scalar_one_or_none()
    else:
        pool_id = tier_row.pool_id

    if pool_id is not None:
        pool_stmt = (
            update(PassPools)
            .where(PassPools.id == pool_id, PassPools.sold_count > 0)
            .values(sold_count=PassPools.sold_count - 1)
            .returning(PassPools.id)
        )
        if (await db.execute(pool_stmt)).scalar_one_or_none() is None:
            logger.error(
                "Releasing pass order %s: pool %s sold_count already 0", pass_order_id, pool_id
            )

    await db.commit()
    logger.info("Released pass order %s (%s)", pass_order_id, new_status)
    return True


async def cancel_payment_intent(payment_intent_id: str, stripeClient: StripeClient) -> bool:
    """
    Asynchronous function to cancel a PaymentIntent so the buyer can no longer pay on it.

    ::param payment_intent_id the Stripe PaymentIntent id
    ::param stripeClient the StripeClient to interface with Stripe

    ::return True if the PaymentIntent is now canceled, False if it succeeded or is still processing
    """

    try:
        await stripeClient.v1.payment_intents.cancel_async(payment_intent_id)
        return True
    except stripe.InvalidRequestError:
        # Stripe refuses to cancel a PaymentIntent that succeeded or is processing. It may also
        # already be canceled, which is fine for us.
        intent = await stripeClient.v1.payment_intents.retrieve_async(payment_intent_id)
        return intent.status == "canceled"


async def expire_stale_holds(stripeClient: StripeClient) -> int:
    """
    Asynchronous function to release every unpaid pass order whose hold has run out, or whose event
    is cancelled: those are what release_cancelled_event couldn't.

    ::param stripeClient the StripeClient to interface with Stripe

    ::return the number of pass orders released
    """

    stale = or_(PassOrders.created_at < pass_hold_start(), lifecycle.cancelled_clause())
    return await _release_unpaid(stale, stripeClient, limit=SWEEP_BATCH_SIZE)


async def release_cancelled_event(event_id: uuid.UUID, stripeClient: StripeClient) -> int:
    """
    Asynchronous function to release every unpaid pass order of an event whose cancel has committed.
    Any it can't, because Stripe is down or a payment is processing, the sweeper retries.

    ::param event_id the cancelled event
    ::param stripeClient the StripeClient to interface with Stripe

    ::return the number of pass orders released
    """

    return await _release_unpaid(PassOrders.event_id == event_id, stripeClient)


async def _release_unpaid(
    condition: ColumnElement[bool], stripeClient: StripeClient, *, limit: int | None = None
) -> int:
    async with AsyncSessionLocal() as db:
        unpaid_orders_query = (
            select(
                PassOrders.id,
                PassOrders.stripe_payment_intent_id,
                case((lifecycle.cancelled_clause(), "canceled"), else_="expired"),
            )
            .join(Events, Events.id == PassOrders.event_id)
            .where(PassOrders.payment_status.in_(UNPAID_HOLD_STATUSES), condition)
            .order_by(PassOrders.created_at)
            .limit(limit)
        )
        unpaid_orders = (await db.execute(unpaid_orders_query)).tuples().all()
        await db.rollback()

        released = 0
        for pass_order_id, payment_intent_id, new_status in unpaid_orders:
            try:
                # Cancel at Stripe first. If the buyer is mid-payment, Stripe refuses and we leave
                # the slot alone; the succeeded webhook will mark it paid, or the next sweep retries.
                if payment_intent_id is not None and not await cancel_payment_intent(
                    payment_intent_id, stripeClient
                ):
                    continue

                if await release_pass_order(
                    pass_order_id,
                    new_status,
                    db,
                    expected_payment_intent_id=payment_intent_id,
                    check_payment_intent=True,
                ):
                    released += 1
            except Exception:
                await db.rollback()
                logger.exception("Failed to release pass order %s", pass_order_id)

        return released


async def run_hold_sweeper(stripeClient: StripeClient) -> None:
    """
    Background loop started in main.py's lifespan. Sweeps once at startup, then on an interval.

    ::param stripeClient the StripeClient to interface with Stripe
    """

    while True:
        try:
            released = await expire_stale_holds(stripeClient)
            if released:
                logger.info("Hold sweeper released %d pass order(s)", released)
            from app.services.wallet import expire_stale_deposits, retry_pending_refunds

            canceled = await expire_stale_deposits(stripeClient)
            if canceled:
                logger.info("Hold sweeper canceled %d unpaid wallet deposit(s)", canceled)
            refunds = await retry_pending_refunds(stripeClient)
            if refunds:
                logger.info("Hold sweeper finished %d pending deposit refund(s)", refunds)
        except Exception:
            logger.exception("Hold sweeper run failed")

        await asyncio.sleep(HOLD_SWEEP_INTERVAL_SECONDS)
