import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal, TypedDict, Unpack
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, func, select, update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.games import Games
from app.models.host_data import Events, LanEvents
from app.models.pass_orders import (
    EventPassTiers,
    PassField,
    PassOrders,
    PassPlayer,
    PassPools,
)
from app.services.pass_holds import expire_stale_holds
from main import app
from tests.support.accounts import Account
from tests.support.fake_stripe import FakeStripe, send_webhook
from tests.support.responses import json_list, json_object


@dataclass(frozen=True)
class Lan:
    """A listed LAN."""

    event_id: uuid.UUID
    slug: str


@dataclass(frozen=True)
class Pass:
    """One pass tier of a LAN."""

    tier_id: uuid.UUID
    lan_slug: str
    event_id: uuid.UUID


@dataclass(frozen=True)
class SlotsTaken:
    tier: int
    shared: int | None  # None if the tier has no shared pass capacity


class OrderDetails(TypedDict, total=False):
    """What the buyer types. Anything left out gets a default."""

    email: str
    name: str | None
    players: list[PassPlayer]
    answers: dict[str, Any]
    team_name: str | None
    org_twitter: str | None


class LanPage(TypedDict, total=False):
    """What else a listed LAN's page shows. Anything left out is empty."""

    description: str
    team_size: int
    details: list[str]
    fee_details: list[str]
    header_img: str
    banner_img: str
    verified: bool
    lat: float
    long: float
    seo_title: str | None
    seo_description: str | None
    usync_pass: bool


async def create_lan(
    *,
    name: str = "Test LAN",
    first_day: date = date(2030, 1, 1),
    last_day: date | None = None,
    start_time: time = time(12),
    timezone: str = "America/New_York",
    cancelled_at: datetime | None = None,
    archived: bool = False,
    game: str = "Halo",
    path: str | None = None,
    location: str = "Testville",
    url: str = "https://example.com",
    owner: Account | None = None,
    host: Account | None = None,
    updated_at: datetime | None = None,
    **page: Unpack[LanPage],
) -> Lan:
    """
    A listed LAN with no pass tiers yet, lasting one day unless given a last one. `start_time` is
    at the venue. `game` is the name of one of uSync's games, or "Conventions". A LAN with a host
    is owned by the host's account, unless given another owner.
    """

    owner = owner or host
    path = path or f"/lan-{uuid.uuid4().hex[:12]}"
    lan = Lan(event_id=uuid.uuid4(), slug=path.removeprefix("/"))
    async with AsyncSessionLocal.begin() as db:
        game_id = None
        if game != "Conventions":
            game_id = (await db.scalars(select(Games.id).where(Games.name == game))).one()
        lan_columns = {
            column: page.pop(column) for column in ("lat", "long", "usync_pass") if column in page
        }
        db.add(
            Events(
                id=lan.event_id,
                event_type="lan",
                hosting="listed",
                user_id=owner.id if owner else None,
                host_profile_id=host.profile_id if host else None,
                name=name,
                game_id=game_id,
                path=path,
                starts_at=datetime.combine(first_day, start_time, ZoneInfo(timezone)),
                end_date=last_day or first_day,
                timezone=timezone,
                external_url=url,
                archived=archived,
                cancelled_at=cancelled_at,
                updated_at=updated_at or clock.now().replace(tzinfo=None),
                **page,
            )
        )
        await db.flush()
        db.add(LanEvents(event_id=lan.event_id, location=location, **lan_columns))
    return lan


async def add_shared_capacity(lan: Lan, capacity: int, *, name: str = "Shared") -> uuid.UUID:
    """A shared pass capacity on the LAN, for add_tier to put tiers under."""

    shared_capacity_id = uuid.uuid4()
    async with AsyncSessionLocal.begin() as db:
        db.add(
            PassPools(id=shared_capacity_id, event_id=lan.event_id, name=name, capacity=capacity)
        )
    return shared_capacity_id


async def add_tier(
    lan: Lan,
    *,
    tier_name: str = "Spectator",
    price_cents: int = 2500,
    capacity: int | None = None,
    shared_capacity_id: uuid.UUID | None = None,
    is_active: bool = True,
    custom_fields: list[PassField] | None = None,
    player_fields: list[PassField] | None = None,
    requires_team: bool = False,
    team_size: int = 1,
) -> Pass:
    """A pass tier on the LAN. Tier names must differ within a LAN."""

    lan_pass = Pass(tier_id=uuid.uuid4(), lan_slug=lan.slug, event_id=lan.event_id)
    async with AsyncSessionLocal.begin() as db:
        db.add(
            EventPassTiers(
                id=lan_pass.tier_id,
                event_id=lan.event_id,
                host_email="host@example.com",
                tier_name=tier_name,
                price_cents=price_cents,
                capacity=capacity,
                pool_id=shared_capacity_id,
                requires_team=requires_team,
                is_active=is_active,
                form_fields=custom_fields or [],
                player_fields=player_fields or [],
                team_size=team_size,
            )
        )
    return lan_pass


async def add_team_pass(lan: Lan, **fields: Any) -> Pass:
    """
    The pass tier of 2 players a team that a listed LAN needs for its bracket.

    ::param fields as add_tier, for any that differ
    """

    return await add_tier(
        lan, **{"tier_name": "Team Pass", "requires_team": True, "team_size": 2} | fields
    )


async def deactivate_tier(lan_pass: Pass) -> None:
    """Stops selling the pass tier, as a host does once its passes are sold."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(EventPassTiers)
            .where(EventPassTiers.id == lan_pass.tier_id)
            .values(is_active=False)
        )


async def create_pass(
    *,
    price_cents: int = 2500,
    capacity: int | None = None,
    shared_capacity: int | None = None,
    custom_fields: list[PassField] | None = None,
) -> Pass:
    """A spectator pass for its own new LAN."""

    lan = await create_lan()
    shared_capacity_id = (
        await add_shared_capacity(lan, shared_capacity) if shared_capacity is not None else None
    )
    return await add_tier(
        lan,
        price_cents=price_cents,
        capacity=capacity,
        shared_capacity_id=shared_capacity_id,
        custom_fields=custom_fields,
    )


async def order_pass(
    client: httpx.AsyncClient,
    lan_pass: Pass,
    **details: Unpack[OrderDetails],
) -> httpx.Response:
    """Orders as a new buyer, unless given an email."""

    return await client.post(
        "/pass-orders/event-form-submission",
        json={
            "pass_tier_id": str(lan_pass.tier_id),
            "team_name": details.get("team_name"),
            "contact_username": details.get("name", "Buyer"),
            "contact_email": details.get("email", f"{uuid.uuid4().hex}@example.com"),
            "player_info": details.get("players", [{"gamertag": "Buyer", "socials": {}}]),
            "custom_fields": details.get("answers", {}),
            "org_twitter": details.get("org_twitter"),
        },
    )


async def slots_taken(client: httpx.AsyncClient, lan_pass: Pass) -> SlotsTaken:
    [tier] = json_list(await client.get(f"/pass-orders/event/{lan_pass.lan_slug}/passes"))
    return SlotsTaken(tier["sold_count"], tier["pool_sold_count"])


async def delete_lan(lan_pass: Pass) -> None:
    """Deletes the LAN but not its parent event, as db-tools can."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(LanEvents).where(LanEvents.event_id == lan_pass.event_id))


async def make_lan_hosted(lan: Lan) -> None:
    """Turns a listed LAN's rows into a hosted LAN's, which only sets a start."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Events)
            .where(Events.id == lan.event_id)
            .values(
                hosting="hosted",
                team_size=4,
                external_url=None,
                fee_details=[],
                end_date=None,
                timezone=None,
            )
        )


async def age_order(order_id: str, minutes: int) -> None:
    """Makes an order look like it was placed this long ago."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(PassOrders)
            .where(PassOrders.id == uuid.UUID(order_id))
            .values(created_at=func.timezone("utc", func.now()) - timedelta(minutes=minutes))
        )


async def order_paid_at(order_id: str) -> datetime | None:
    async with AsyncSessionLocal() as db:
        paid_at = await db.execute(
            select(PassOrders.paid_at).where(PassOrders.id == uuid.UUID(order_id))
        )
        return paid_at.scalar_one()


async def has_paid_date(order_id: str) -> bool:
    return await order_paid_at(order_id) is not None


async def mark_email_unsent(order_id: str, recipient: Literal["buyer", "host"]) -> None:
    """Makes an order look like the app stopped before sending this email."""

    sent_at = "receipt_email_sent_at" if recipient == "buyer" else "host_confirmation_sent_at"
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(PassOrders).where(PassOrders.id == uuid.UUID(order_id)).values({sent_at: None})
        )


@dataclass(frozen=True)
class Order:
    id: str
    payment_intent: dict[str, Any]


async def start_payment(client: httpx.AsyncClient, order_id: str) -> httpx.Response:
    return await client.post(f"/pass-orders/{order_id}/payment-intent")


async def place_order(
    client: httpx.AsyncClient, lan_pass: Pass, **details: Unpack[OrderDetails]
) -> str:
    return json_object(await order_pass(client, lan_pass, **details))["pass_order_id"]


async def order_up_to_payment(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    lan_pass: Pass,
    **details: Unpack[OrderDetails],
) -> Order:
    order_id = await place_order(client, lan_pass, **details)
    started = json_object(await start_payment(client, order_id))
    [payment_intent] = [
        intent
        for intent in fake_stripe.payment_intents.values()
        if intent["client_secret"] == started["client_secret"]
    ]
    return Order(order_id, payment_intent)


async def stripe_confirms_payment(client: httpx.AsyncClient, order: Order) -> None:
    order.payment_intent["status"] = "succeeded"
    webhook = await send_webhook(client, "payment_intent.succeeded", order.payment_intent)
    assert webhook.status_code == 200


async def buy_pass(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    lan_pass: Pass,
    **details: Unpack[OrderDetails],
) -> Order:
    order = await order_up_to_payment(client, fake_stripe, lan_pass, **details)
    await stripe_confirms_payment(client, order)
    return order


async def refund(
    client: httpx.AsyncClient, order: Order, *, amount_refunded: int, refunded: bool
) -> None:
    charge = {
        "id": "ch_test1",
        "object": "charge",
        "payment_intent": order.payment_intent["id"],
        "amount": order.payment_intent["amount"],
        "amount_refunded": amount_refunded,
        "refunded": refunded,
        "status": "succeeded",
        "metadata": {},
    }
    webhook = await send_webhook(client, "charge.refunded", charge)
    assert webhook.status_code == 200


async def refund_in_full(client: httpx.AsyncClient, order: Order) -> None:
    await refund(client, order, amount_refunded=order.payment_intent["amount"], refunded=True)


async def order_status(client: httpx.AsyncClient, order_id: str) -> str:
    return json_object(await client.get(f"/pass-orders/{order_id}/receipt"))["payment_status"]


async def stripe_rejects_payment(client: httpx.AsyncClient, order: Order) -> None:
    webhook = await send_webhook(client, "payment_intent.payment_failed", order.payment_intent)
    assert webhook.status_code == 200


async def order_with_status(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    lan_pass: Pass,
    status: str,
    **details: Unpack[OrderDetails],
) -> Order:
    order = await order_up_to_payment(client, fake_stripe, lan_pass, **details)
    match status:
        case "payment_failed":
            await stripe_rejects_payment(client, order)
        case "paid":
            await stripe_confirms_payment(client, order)
        case "refunded":
            await stripe_confirms_payment(client, order)
            await refund_in_full(client, order)
        case "expired":
            await age_order(order.id, minutes=31)
            await expire_stale_holds(app.state.stripe)
        case "canceled":
            order.payment_intent["status"] = "canceled"
            await send_webhook(client, "payment_intent.canceled", order.payment_intent)
    assert await order_status(client, order.id) == status
    return order
