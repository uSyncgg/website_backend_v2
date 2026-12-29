import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from timezonefinder import timezone_at

from app.core.errors import Conflict, InvalidFields, required
from app.models.host_data import Events, LanEvents
from app.schemas.addresses import PickedAddressFields, PickedMatch
from app.services import address_lookup
from app.services.event_dates import is_after_last_day

# Where a LAN or convention is held, whether it's listed or hosted: picking the match for its
# address, what publishing or changing it needs, and what's stored. Pages show the city and state and the pin.
# The typed and matched addresses are only for those who may see_address (event_permissions).

# The keys of PickedAddressFields. Events that aren't in person have none of them.
MATCH_KEY = "addressMatch"
FORM_KEYS = frozenset({"address", MATCH_KEY})


@dataclass(frozen=True)
class LanAddress:
    """An address with its picked match, ready for a LAN."""

    _typed: str
    _match: PickedMatch

    @property
    def timezone(self) -> str:
        return self._match.timezone

    def new_lan(self, event_id: uuid.UUID) -> LanEvents:
        """The new LAN's lan_events row. Its event has to be given the timezone too."""

        return LanEvents(
            event_id=event_id,
            location=f"{self._match.city}, {self._match.state}",
            typed_address=self._typed,
            matched_address=self._match.address,
            pin_state="exact",
            lat=self._match.latitude,
            long=self._match.longitude,
        )


async def pick(reference: str) -> PickedMatch:
    """
    The match a host picked, with its timezone. Refused if it's not found any more. Commit or close
    any database session first, as for any address lookup.

    Raises AddressSearchDown.
    """

    match = await address_lookup.fetch(reference)
    if match is None:
        raise InvalidFields.one(
            "reference", "That address can't be found any more. Search for it again."
        )
    timezone = timezone_at(lng=match.longitude, lat=match.latitude)
    if timezone is None:
        raise ValueError(f"No timezone at {match.latitude}, {match.longitude}")
    return PickedMatch(
        address=match.address,
        city=match.city,
        state=match.state,
        latitude=match.latitude,
        longitude=match.longitude,
        timezone=timezone,
    )


def address_to_publish(form: PickedAddressFields) -> LanAddress:
    """A LAN's address from its form, refused if it's missing or has no picked match."""

    typed = required(form.address or None, "address", "Add where the event is held.")
    match = required(
        form.address_match, "address", "Search for the address and pick one of the matches."
    )
    return LanAddress(typed, match)


async def change_address(
    event: Events, typed: str, match: PickedMatch, db: AsyncSession
) -> LanEvents:
    """
    Moves a published LAN to a new address, with its timezone. Its start stays the same moment, so
    it's refused if the event would then end before the day it starts. The caller has locked the
    event, and commits.
    """

    address = LanAddress(typed, match)
    if (
        event.starts_at is not None
        and event.end_date is not None
        and is_after_last_day(event.end_date, address.timezone, event.starts_at)
    ):
        raise InvalidFields.one(
            "address",
            "In this address's timezone, the event would end before the day it starts.",
        )
    event.timezone = address.timezone
    # A merge leaves alone the columns new_lan doesn't set, such as whether uSync sells its passes.
    return await db.merge(address.new_lan(event.id))


def set_free_text(lan: LanEvents, place: str) -> None:
    """Changes the place of a LAN without an address. The caller has locked its event."""

    if lan.typed_address is not None:
        raise Conflict(
            "This LAN's place comes from its address. Search for the new address to change it."
        )
    lan.location = place
