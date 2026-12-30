import re
import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)
from pydantic.alias_generators import to_camel

from app.models.brackets import PaymentsData

# Request bodies for /brackets (responses are in bracket_responses.py, which can import the
# services' types because no service imports it). The frontend speaks camelCase (the shape the
# bracket pages use), so fields take camelCase aliases and also accept snake_case.


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class SignupQuestion(CamelModel):
    label: str = Field(min_length=1, max_length=120)
    type: str = Field(default="text", pattern="^(text|select)$")
    options: str = Field(default="", max_length=1000)
    required: bool = False


class SignupForm(CamelModel):
    player_fields: list[str] = Field(default_factory=list, max_length=10)
    questions: list[SignupQuestion] = Field(default_factory=list, max_length=20)


FIRST_YEAR = 2000
LAST_YEAR = 2100


def within_supported_years[Day: date](day: Day) -> Day:
    """
    Refuses dates no event could have. Changing timezone near the first or last date Python can
    hold overflows, so those can't be stored or compared.
    """

    if not FIRST_YEAR <= day.year <= LAST_YEAR:
        raise ValueError(f"Pick a date between {FIRST_YEAR} and {LAST_YEAR}.")
    return day


def _has_null_character(value: object) -> bool:
    if isinstance(value, str):
        return "\0" in value
    if isinstance(value, list):
        return any(_has_null_character(item) for item in value)
    if isinstance(value, dict):
        return any(_has_null_character(item) for item in value.values())
    return False


# Shared by the forms that create, edit and draft an event, so none of them can save a value
# another refuses.
EventName = Annotated[str, Field(min_length=1, max_length=80)]
GameKey = Annotated[str, Field(min_length=1, max_length=60)]
GameDetailKey = Annotated[str, Field(max_length=80)]
FormatKey = Annotated[str, Field(min_length=1, max_length=40)]
ONE_TEAM_SIZE = re.compile("^([1-9]|10)v([1-9]|10)$")
TeamSizeText = Annotated[str, Field(pattern=ONE_TEAM_SIZE.pattern)]
BestOf = Annotated[int, Field(ge=1, le=9)]
EntrantLimit = Annotated[int, Field(ge=2, le=1024)]
PlatformKey = Annotated[str, Field(pattern="^(pc_allowed|console_only)$")]
Restriction = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Restrictions = Annotated[list[Restriction], Field(max_length=10)]
AdminPicks = Annotated[list[str], Field(max_length=10)]
Venue = Annotated[str, Field(max_length=200)]
EntryFeeText = Annotated[str, Field(max_length=40)]
PrizeText = Annotated[str, Field(max_length=200)]
EventDescription = Annotated[str, Field(max_length=5000)]
NoShowMinutes = Annotated[int, Field(ge=0, le=240)]
EventStart = Annotated[datetime, AfterValidator(within_supported_years)]


class EventFields(CamelModel):
    """The base of every form that sets an event's fields."""

    @field_validator("*", mode="before")
    @classmethod
    def no_null_characters(cls, value: object) -> object:
        # Postgres can't store one, in text or JSON.
        if _has_null_character(value):
            raise ValueError("Remove the null character from this text.")
        return value


class MoneySettings(EventFields):
    """
    An event's entry fee and prize (GLOSSARY.md). All optional: leaving them out is a free event.
    The service checks the combination (app.services.event_money.money_settings).
    """

    # Per player, in cents; 0 or null = free entry.
    entry_fee_cents: int | None = Field(default=None, ge=0, le=50_000)
    prize_funding: Literal["guaranteed", "entry_funded"] | None = None
    # Guaranteed events: whole dollars, in cents.
    guarantee_cents: int | None = Field(default=None, gt=0, le=10_000_000)
    # Entry-funded events: the host's cut of the pool after the platform fee, in basis points.
    host_cut_bps: int | None = Field(default=None, ge=0, le=5_000)
    # The prize pool's split by placement, in basis points (100 = 1%), adding up to 10000.
    payout_structure: list[int] | None = Field(default=None, min_length=1, max_length=16)


DEFAULT_PLATFORM = "pc_allowed"
DEFAULT_ENTRY_FEE_TEXT = "Free"


class EventCreate(MoneySettings):
    host_profile: str
    name: EventName
    event_type: str = Field(pattern="^(league|lan|tournament)$")
    game: GameKey = Field(description="A game key from /brackets/meta")
    game_title: GameDetailKey | None = Field(
        default=None, description="A title key, for games that have titles"
    )
    game_mode: GameDetailKey | None = Field(
        default=None, description="A mode key, for games that have modes"
    )
    ruleset: GameDetailKey | None = Field(
        default=None, description="A ruleset key from /brackets/meta, for games that have rulesets"
    )
    format: FormatKey
    team_size: TeamSizeText
    best_of: BestOf
    final_best_of: BestOf | None = None
    max_entrants: EntrantLimit | None = None
    min_entrants: EntrantLimit | None = None
    platform: PlatformKey = DEFAULT_PLATFORM
    restrictions: Restrictions = Field(default_factory=list)
    admins: AdminPicks = Field(default_factory=list)
    starts_at: EventStart
    venue: Venue = ""
    entry_fee: EntryFeeText = DEFAULT_ENTRY_FEE_TEXT
    prize: PrizeText = ""
    description: EventDescription = ""
    # Ignored: hosts pick a ruleset instead. Still accepted so older clients don't get a 422.
    rules: str = Field(default="", max_length=5000)
    registration_open: bool = True
    no_show_minutes: NoShowMinutes | None = None
    payments: PaymentsData = Field(default_factory=PaymentsData)
    signup_form: SignupForm = Field(default_factory=SignupForm)


class EventUpdate(MoneySettings):
    name: EventName | None = None
    description: EventDescription | None = None
    # Ignored, as on EventCreate.
    rules: str | None = Field(default=None, max_length=5000)
    # Can change only while the bracket is a draft (dropped after, like best_of).
    ruleset: GameDetailKey | None = None
    prize: PrizeText | None = None
    venue: Venue | None = None
    best_of: BestOf | None = None
    final_best_of: BestOf | None = None
    max_entrants: EntrantLimit | None = None
    min_entrants: EntrantLimit | None = None
    platform: PlatformKey | None = None
    restrictions: Restrictions | None = None
    registration_open: bool | None = None
    no_show_minutes: NoShowMinutes | None = None


class EventDelay(CamelModel):
    starts_at: EventStart
    reason: str = Field(default="", max_length=300)


class Registration(CamelModel):
    # Every entry comes from a team (its public id), entered by its owner or a captain.
    team_id: str | None = None
    # Exactly the event's team size in players from the team (profile public ids); in a solo event
    # the one player who'll compete, the captain or a teammate.
    players: list[str] = Field(default_factory=list, max_length=10)
    email: str = Field(max_length=200)
    answers: dict[str, str] = Field(default_factory=dict)
    pass_name: str | None = Field(default=None, alias="pass", max_length=80)
    # Events with an entry fee: 'team' (the captain pays for everyone) or 'each' (every player
    # pays their own; needs Auto-Pay on for everyone but the captain).
    pay_mode: Literal["team", "each"] | None = None

    @field_validator("email")
    @classmethod
    def email_shape(cls, v: str) -> str:
        v = v.strip()
        if "@" not in v or "." not in v.split("@")[-1] or " " in v:
            raise ValueError("Enter a valid email.")
        return v

    @field_validator("answers")
    @classmethod
    def answer_lengths(cls, v: dict[str, str]) -> dict[str, str]:
        if len(v) > 30 or any(len(k) > 120 or len(x) > 1000 for k, x in v.items()):
            raise ValueError("Answers are too long.")
        return {k: x.strip() for k, x in v.items()}


class AutoPayRequest(CamelModel):
    # The team asking, and the teammates (profile public ids) to ask to turn Auto-Pay on.
    team_id: str = Field(min_length=1, max_length=64)
    players: list[str] = Field(min_length=1, max_length=10)


class PlayersUpdate(CamelModel):
    players: list[str] = Field(max_length=10)
    # Which entry, when the account acts for several (a team's entries in a solo event).
    entrant_id: str | None = None


class SeedsUpdate(CamelModel):
    seeds: list[str] = Field(max_length=1024)


class MatchScore(CamelModel):
    score_a: int = Field(ge=0, le=9)
    score_b: int = Field(ge=0, le=9)


class Ruling(CamelModel):
    action: Literal["award", "clear", "uphold"]
    score_a: int | None = Field(default=None, ge=0, le=9)
    score_b: int | None = Field(default=None, ge=0, le=9)
    forfeit: bool = False


class NotificationsRead(BaseModel):
    ids: list[uuid.UUID] | None = None


class AdminInvite(CamelModel):
    profile: str = Field(min_length=1, max_length=64)


class AdminResponse(CamelModel):
    accept: bool
