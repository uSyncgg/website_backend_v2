from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.host_data import LanEvents
from app.services import event_permissions as permissions

# The address of a published LAN, for those who run it. How addresses work is in lan_address.


class EventAddressView(TypedDict):
    address: str | None
    matchedAddress: str | None


async def published_address(user_id: str, event_id: str, db: AsyncSession) -> EventAddressView:
    """
    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(
        user_id, event_id, "see_address", db, lock=False
    )
    lan = await db.get(LanEvents, acting.target.event.id)
    return address_view(lan)


def address_view(lan: LanEvents | None) -> EventAddressView:
    return {
        "address": lan.typed_address if lan else None,
        "matchedAddress": lan.matched_address if lan else None,
    }
