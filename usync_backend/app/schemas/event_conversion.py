from pydantic import ConfigDict, model_validator

from app.schemas.brackets import (
    AdminPicks,
    BestOf,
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


class ConvertedEventOut(PublishedEventOut):
    bracket_public_id: str
