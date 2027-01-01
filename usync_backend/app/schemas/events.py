import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.models.host_data import Hosting, PrizeBasis, Region, Season
from app.schemas.users import ProfileSummary
from app.services.stage_names import ListedStage, Stage


class PageHost(BaseModel):
    """What the page of an event, listed platform or League Parent says of who runs it."""

    # The profile shown as the host, if there is one.
    host: ProfileSummary | None
    has_owner: bool = Field(
        description="Whether an account can manage it. One with none can be claimed if it's listed"
    )


class LeaguesOut(BaseModel):
    """
    Validation class for the response payload information related to the /events/leagues endpoint.
    """

    model_config = ConfigDict(from_attributes=True)

    # events.id - what a host claims. Added, not renamed, so older frontends ignore it.
    event_id: uuid.UUID | None = None

    name: str
    seasonality: str = Field(
        description="When the league runs, as one text: its old season text, or else its seasons, or"
        " else its dates."
    )
    seasons: list[Season] = Field(description="The seasons it runs in, in the order of the year.")
    season_text: str | None = Field(
        description="Only for a league from before `seasons`, until someone gives it seasons or a"
        " start date."
    )
    start_date: date | None = Field(
        description="Null if it has no start, or it's between seasons: the last season's dates"
        " aren't shown."
    )
    end_date: date | None = Field(description="Its last day. Null if unknown, or as start_date is.")
    timezone: str | None = Field(description="Which timezone its dates are in. Null without any.")
    details: list[str]
    region: str
    team_size: str
    fee_details: list[str]
    url: str
    header_img: str
    banner_img: str
    header_img_is_default: bool
    verified: bool
    stage: ListedStage
    path: str
    group: str | None
    is_hs: bool
    is_college: bool
    seo_title: str
    seo_description: str
    game: str


class LeagueInformationOut(LeaguesOut, PageHost):
    """A listed league's information page."""


class LeagueParentsOut(BaseModel):
    """
    Validation class for the parent response payload information related to leagues.
    """

    model_config = ConfigDict(from_attributes=True)

    # events.id (the parent table calls it `id`), sent as event_id like every other listing.
    event_id: uuid.UUID | None = Field(
        default=None, validation_alias=AliasChoices("event_id", "id")
    )

    name: str
    banner_img: str
    header_img: str
    verified: bool
    path: str
    game: str
    leagues: list[LeaguesOut] = []
    is_hs: bool
    is_college: bool
    seo_title: str | None
    seo_description: str | None


class LeagueParentInformationOut(LeagueParentsOut, PageHost):
    """A League Parent's page, with its divisions."""


class LanBracketOut(BaseModel):
    """A LAN's published bracket, which its page links to ("View bracket")."""

    public_id: str = Field(description="The bracket's public page is /brackets/{public_id}.")
    status: Literal["published", "complete"]


class LanFields(BaseModel):
    """
    What the API shows of a LAN, in listings and on its own page.
    """

    model_config = ConfigDict(from_attributes=True)

    # events.id - what a host claims. Added, not renamed, so older frontends ignore it.
    event_id: uuid.UUID | None = None

    name: str
    date: str
    location: str
    details: list[str]
    fee_details: list[str]
    url: str
    header_img: str
    banner_img: str
    header_img_is_default: bool
    verified: bool
    # Whether it's a Past Event.
    archived: bool
    path: str
    lat: float
    long: float
    pin_is_approximate: bool = Field(description="Whether the pin is only near the venue")
    game: str
    seo_title: str
    seo_description: str
    usync_pass: bool


class LansOut(LanFields):
    """
    Validation class for the response payload information related to the /events/lans endpoint.
    """

    stage: ListedStage


class InformationPage(BaseModel):
    """What an event's page and its card also say of it, as it can be listed or hosted."""

    hosting: Hosting
    bracket_public_id: str | None = Field(
        description="A hosted event's bracket, whose public page is /brackets/{bracket_public_id}."
        " Null for a listed event, even one with a staff-built bracket."
    )
    # The first is a listed event's, the second a hosted one's.
    stage: ListedStage | Stage
    team_size: str | None
    staff_fee_details: list[str] = Field(
        description="What uSync staff wrote of a listed event's cost, shown instead of its entry fee"
        " and prize. Empty if they wrote nothing, and for a hosted event."
    )
    # Per player, or per person at a convention. 0 is free, and null is an event that doesn't say.
    entry_fee_cents: int | None
    # Null with a basis is a prize pool that entry fees pay for, so it has no set amount.
    prize_cents: int | None
    prize_basis: PrizeBasis | None
    entry_fee_text: str | None = Field(
        description="What a hosted event's host says of its fee, such as one paid outside uSync."
        " Null if they say nothing, and for a listed event."
    )
    prize_text: str | None = Field(
        description="What a hosted event's host says of its prize. Null if they say nothing, and"
        " for a listed event."
    )


class LanInformationOut(LanFields, InformationPage, PageHost):
    """A LAN's information page. A hosted one's `url` is its bracket's public page."""

    passes_on_sale: bool = Field(
        description="Whether its pass page has any pass to show now, sold out or not. Always false"
        " for a hosted LAN, which has no pass page."
    )


class TournamentOut(InformationPage, PageHost):
    """A tournament's information page. A hosted one's `url` is its bracket's public page."""

    event_id: uuid.UUID
    name: str
    description: str
    game: str
    game_title: str | None
    game_mode: str | None
    platform: str
    best_of: int
    # Both empty for a hosted tournament.
    regions: list[Region]
    skills: list[str]
    details: list[str] = Field(
        description="What uSync wrote of a listed event, or else its description and team size"
    )
    fee_details: list[str] = Field(
        description="What uSync wrote of a listed event's cost, or else its entry fee and prize"
    )
    starts_at: datetime
    end_date: date | None = Field(description="Its last day, in `timezone`. Null if it doesn't say")
    timezone: str | None
    url: str
    header_img: str
    banner_img: str
    header_img_is_default: bool
    verified: bool
    path: str
    seo_title: str
    seo_description: str


class ListedTournamentOut(InformationPage):
    """A listed tournament's card on its game's tournaments page."""

    event_id: uuid.UUID
    name: str
    starts_at: datetime
    path: str


class WagersOut(BaseModel):
    """
    Validation class for the response payload information related to the /events/wagers endpoint.
    """

    model_config = ConfigDict(from_attributes=True)

    # events.id - what a host claims. Added, not renamed, so older frontends ignore it.
    event_id: uuid.UUID | None = None

    name: str
    fee_details: list[str]
    details: list[str]
    restrictions: dict[str, str | list[str]]
    availability: list[str]
    url: str
    header_img: str
    banner_img: str
    # The row's own `verified` doesn't count once it has a host.
    verified: bool = Field(validation_alias=AliasChoices("is_verified", "verified"))
    path: str
    seo_title: str | None
    seo_description: str | None
    game: str


class XpsOut(BaseModel):
    """
    Validation class for the response payload information related to the /events/h2h endpoint.
    """

    model_config = ConfigDict(from_attributes=True)

    # events.id - what a host claims. Added, not renamed, so older frontends ignore it.
    event_id: uuid.UUID | None = None

    name: str
    details: list[str]
    fee_details: list[str]
    restrictions: dict[str, str | list[str]]
    availability: list[str]
    url: str
    header_img: str
    banner_img: str
    # The row's own `verified` doesn't count once it has a host.
    verified: bool = Field(validation_alias=AliasChoices("is_verified", "verified"))
    path: str
    seo_title: str | None
    seo_description: str | None
    game: str


class PlatformInformationOut(WagersOut, PageHost):
    """A listed platform's page. A wager's and a head-to-head's have the same fields."""
