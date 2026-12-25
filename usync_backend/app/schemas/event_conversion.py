from pydantic import ConfigDict, model_validator

from app.models.host_data import PrizeBasis
from app.schemas.brackets import (
    AdminPicks,
    BestOf,
    CamelModel,
    EntrantLimit,
    EntryFeeText,
    FormatKey,
    GameDetailKey,
    MoneySettings,
    NoShowMinutes,
    PlatformKey,
    PrizeText,
    Restrictions,
    SignupForm,
    TeamSizeText,
)
from app.schemas.event_drafts import ListedCents, ProfilePublicId, PublishedEventOut


class ConversionFields(MoneySettings):
    """
    What a host fills in to convert a listed event to hosted, named as in HostedDraftFields, whose
    checks it goes through. Unset fields are missing, as when publishing.
    """

    host_profile: ProfilePublicId | None = None
    team_size: TeamSizeText | None = None
    game_title: GameDetailKey | None = None
    game_mode: GameDetailKey | None = None
    ruleset: GameDetailKey | None = None
    format: FormatKey | None = None
    best_of: BestOf | None = None
    final_best_of: BestOf | None = None
    max_entrants: EntrantLimit | None = None
    min_entrants: EntrantLimit | None = None
    restrictions: Restrictions | None = None
    platform: PlatformKey | None = None
    no_show_minutes: NoShowMinutes | None = None
    signup_form: SignupForm | None = None
    # Looser than what a hosted event may charge, as in HostedDraftFields: the host may start from
    # what the listing charged, and hears of its limits along with the form's other problems.
    entry_fee_cents: ListedCents | None = None
    entry_fee: EntryFeeText | None = None
    prize: PrizeText | None = None
    admins: AdminPicks | None = None


class ConversionForm(ConversionFields):
    """
    What converting takes. A key it doesn't know is refused, so a client can't think it changed
    something the event keeps, such as its name.
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def refuse_unknown_keys_at_any_depth(cls, sent: object) -> object:
        # As in EventDraftForm: the config stops at the form's own keys.
        ConversionFields.model_validate(sent, extra="forbid")
        return sent


class ConversionStartOut(CamelModel):
    """
    What the listing already says, named as in ConversionForm. Null where it doesn't say. A listed
    event's facts can be outside a hosted event's limits, which converting checks.
    """

    host_profile: str | None
    entry_fee_cents: int | None
    team_size: str | None
    game_title: str | None
    game_mode: str | None
    best_of: int | None
    platform: str | None
    # The advertised prize, for reference. The form has its own prize settings.
    prize_cents: int | None
    prize_basis: PrizeBasis | None


class ConvertedEventOut(PublishedEventOut):
    bracket_public_id: str
