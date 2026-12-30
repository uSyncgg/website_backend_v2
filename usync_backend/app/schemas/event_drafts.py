import uuid
from datetime import date, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    StringConstraints,
)

from app.models.brackets import PaymentsData
from app.models.host_data import Hosting, PrizeBasis, Region
from app.schemas.addresses import AddressFields, PickedAddressFields
from app.schemas.brackets import (
    AdminPicks,
    BestOf,
    CamelModel,
    EntrantLimit,
    EntryFeeText,
    EventDescription,
    EventFields,
    EventName,
    FormatKey,
    GameDetailKey,
    GameKey,
    MoneySettings,
    NoShowMinutes,
    PlatformKey,
    PrizeText,
    Restrictions,
    SignupForm,
    TeamSizeText,
    within_supported_years,
)
from app.schemas.event_images import OwnImagesOut
from app.schemas.form_reading import RefusesUnknownKeys

# A convention is published as a listed LAN, so this is the only place it has a type of its own.
DraftEventType = Literal["league", "lan", "tournament", "convention"]


def _absolute_https(url: str) -> str:
    try:
        parts = urlsplit(url)
        is_absolute = parts.scheme == "https" and "." in (parts.hostname or "")
    except ValueError:
        is_absolute = False
    # urlsplit drops line breaks and tabs instead of refusing them.
    if not is_absolute or any(character.isspace() for character in url):
        raise ValueError("Enter a full link that starts with https://.")
    return url


ExternalUrl = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=2048),
    AfterValidator(_absolute_https),
]
DraftStart = Annotated[AwareDatetime, AfterValidator(within_supported_years)]
EventDay = Annotated[date, AfterValidator(within_supported_years)]
# What a listed event's money columns can hold. uSync never handles that money, so there's no cap.
ListedCents = Annotated[int, Field(ge=0, le=2_147_483_647)]
ProfilePublicId = Annotated[str, Field(min_length=1, max_length=64)]
# A listed tournament from before these were fixed can have others.
SkillLevel = Literal["Novice", "Amateur", "Expert", "Agent", "Master", "Challenger"]


class EventSetupFields(EventFields):
    """What every form that posts or converts an event has, each field checked on its own."""

    game_title: GameDetailKey | None = None
    game_mode: GameDetailKey | None = None
    platform: PlatformKey | None = None
    team_size: TeamSizeText | None = None
    best_of: BestOf | None = None


class HostProfileFields(EventFields):
    """Who an event is posted or converted by. One uSync staff post has no host profile."""

    host_profile: ProfilePublicId | None = None


class HostedSetupFields(MoneySettings, HostProfileFields, EventSetupFields):
    """What a host settles for uSync to run their event, whether they publish or convert it."""

    # Looser than what a hosted event may charge, which publishing and converting check: the form
    # may start from what a listed event charged.
    entry_fee_cents: ListedCents | None = None
    admins: AdminPicks | None = None
    format: FormatKey | None = None
    ruleset: GameDetailKey | None = None
    final_best_of: BestOf | None = None
    max_entrants: EntrantLimit | None = None
    min_entrants: EntrantLimit | None = None
    restrictions: Restrictions | None = None
    entry_fee: EntryFeeText | None = None
    prize: PrizeText | None = None
    no_show_minutes: NoShowMinutes | None = None
    signup_form: SignupForm | None = None


class EventFactFields(EventSetupFields):
    """What a form has for an event of any kind, new or already posted."""

    name: EventName | None = None
    description: EventDescription | None = None
    game: GameKey | None = None
    # Needs its UTC offset, or publishing couldn't tell whether it has passed.
    starts_at: DraftStart | None = None


class SharedEventFields(EventFactFields):
    """What a form has for a new event of any kind, listed or hosted. Unset fields are missing."""

    event_type: DraftEventType | None = None


class SharedDraftFields(HostProfileFields, SharedEventFields):
    """
    The fields of a Draft Event's form that both listed and hosted events use, each checked on its
    own. Unset fields aren't filled in yet. Keys it doesn't have are ignored, so an old draft can
    always be read.
    """

    hosting: Hosting | None = None


class HostedFormFields(AddressFields, HostedSetupFields, SharedDraftFields):
    """What a host fills in for a hosted event."""

    payments: PaymentsData | None = None


class HostedDraftFields(PickedAddressFields, HostedFormFields):
    """What publishing a hosted event reads from a draft."""


class ListedFactFields(AddressFields, EventFactFields):
    """What a form has for a listed event, whoever fills it in and whether or not it's posted yet."""

    external_url: ExternalUrl | None = None
    entry_fee_cents: ListedCents | None = None
    prize_cents: ListedCents | None = None
    prize_basis: PrizeBasis | None = None
    regions: list[Region] | None = Field(default=None, max_length=9)
    skills: list[SkillLevel] | None = Field(default=None, max_length=6)
    end_date: EventDay | None = Field(
        default=None,
        description="Needed for a LAN or convention. A tournament without one is over once it"
        " starts, and one with it needs its `timezone` too",
    )


class ListedEventFields(ListedFactFields, SharedEventFields):
    """What a new listed event's form has, whether a host or uSync staff fill it in."""


class ListedFormFields(ListedEventFields, SharedDraftFields):
    """What a host fills in for a listed event."""


class PickedListedFields(PickedAddressFields, ListedEventFields):
    """ListedEventFields with the match picked for the address: what posting a listed event reads."""


class ListedDraftFields(PickedListedFields, ListedFormFields):
    """What publishing a listed event reads from a draft."""


class EventDraftFields(ListedFormFields, HostedFormFields):
    """
    Everything a draft's form can hold, for listed and hosted events together, so a draft can
    switch between them without losing anything.
    """


class EventDraftForm(EventDraftFields, RefusesUnknownKeys):
    """What a host saves. A key it doesn't know is refused, so a typo doesn't lose their work."""

    known_fields = EventDraftFields


class SavedDraftFields(OwnImagesOut, PickedAddressFields, EventDraftFields):
    """
    A draft's form as its owner reads it. Only uploads change its images, and only picking an
    address sets its match, never the form.
    """


class EventDraftOut(CamelModel):
    id: uuid.UUID
    form: SavedDraftFields
    created_at: datetime
    updated_at: datetime


class PublishedEventOut(CamelModel):
    id: uuid.UUID
    hosting: Hosting
    path: str


class PublishedDraftOut(PublishedEventOut):
    bracket_public_id: str | None = Field(
        description="What a hosted event's pages are found by. Null for a listed event"
    )


class FieldErrorOut(CamelModel):
    field: str = Field(
        description="The form's key, such as `startsAt`. A player who can't be an event admin is on"
        " `admins.` and their profile id, such as `admins.k3v9x2m1qa`, one error for each"
    )
    message: str


class DraftProblemsOut(CamelModel):
    errors: list[FieldErrorOut] = Field(
        description="What's wrong with the form, as in the 422 publishing answers with. A field can"
        " have more than one"
    )
    refusals: list[str] = Field(
        description="Why the account can't publish it whatever the form's other fields say, such"
        " as bracket hosting being off or being at the event limit"
    )
