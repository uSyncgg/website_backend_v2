import uuid
from collections.abc import Sequence

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    AfterCommit,
    LoginClaims,
    VerifiedEvents,
    VerifiedEventsCache,
    get_after_commit,
    get_db,
    get_openai,
    get_verified_cache,
    verify_sitemap_token,
    verify_supabase_jwt,
)
from app.core.limiter import MODERATE, STRICT_ADDRESS_SEARCH, STRICT_IMAGE_UPLOAD, limiter
from app.models.host_data import WagerEvents, XpEvents
from app.schemas.addresses import AddressPickIn, EventAddressOut
from app.schemas.event_conversion import ConversionStartOut, ConvertedEventOut, SentConversionForm
from app.schemas.event_drafts import PublishedEventOut
from app.schemas.event_images import OwnImagesOut
from app.schemas.events import (
    LanBracketOut,
    LanInformationOut,
    LansOut,
    LeagueInformationOut,
    LeagueParentInformationOut,
    LeagueParentsOut,
    LeaguesOut,
    ListedTournamentOut,
    PlatformInformationOut,
    TournamentOut,
    WagersOut,
    XpsOut,
)
from app.schemas.lan_brackets import CreatedLanBracketOut
from app.schemas.listing_edits import OwnListingToEditOut, SentListingEdit
from app.schemas.own_listings import ListedGroup, OwnListingsOut
from app.schemas.profile_events import ProfileEventsOut
from app.schemas.staff_passes import StaffPassBracketCreate
from app.services.event_cancelling import CancelledEvent, cancel_as_owner
from app.services.event_converting import (
    ConversionStartView,
    ConvertedEventView,
    conversion_start,
    convert_to_hosted,
)
from app.services.event_deleting import delete_event as delete_whole_event
from app.services.event_editing import change_address, remove_image, upload_image
from app.services.event_identity import PublishedEventView
from app.services.event_images import EventImage
from app.services.event_pages import (
    lan_information_page,
    listed_tournaments,
    tournament_information_page,
)
from app.services.events import (
    EventUnion,
    get_all_lans,
    get_event_by_path,
    get_lans,
    get_league_children,
    get_league_parents,
    get_leagues,
    get_verified_events,
    get_verified_events_type,
    get_wagers,
    get_xps,
    invalidate_verified_events_cache,
    invalidate_verified_events_type_cache,
    league_information_page,
    league_nesting,
)
from app.services.finding_listings import own_listing_to_edit
from app.services.listed_brackets import create_listed_bracket, published_bracket
from app.services.listed_editing import edit_listing
from app.services.own_listings import own_listings
from app.services.profile_events import profile_events
from app.services.published_address import EventAddressView, published_address

router = APIRouter(prefix="/events", tags=["Events"])

EventModel = LeaguesOut | LansOut | PlatformInformationOut


@router.get("/leagues/{game}/{parent}/children", response_model=list[LeaguesOut])
async def league_children(
    game: str, parent: str, db: AsyncSession = Depends(get_db)
) -> Sequence[LeaguesOut]:
    """
    Calls functionality to return the league children within a parent.

    ::param game the game the user is looking at
    ::param parent the parent league that owns the children
    ::param db the asynchronous db session

    ::return a list of the League response model
    """

    return await get_league_children(game, parent, db)


@router.get(
    "/leagues/{game}/{path:path}/information",
    response_model=LeagueParentInformationOut | LeagueInformationOut,
)
async def league_information(
    path: str, game: str, db: AsyncSession = Depends(get_db)
) -> LeagueInformationOut | LeagueParentInformationOut:
    """
    GET route to fetch leagues or their parents.

    ::param path the string containing the frontend path slug
    ::param game the string containing the game
    ::param db the Asynchronous Session depending on the local session to acquire the db object

    ::return either a league parent or a league validated by either the LeagueParentInformationOut or LeagueInformationOut schema
    """

    return await league_information_page(path, game, db)


@router.get("/leagues/{game}", response_model=list[LeaguesOut | LeagueParentsOut])
async def leagues(
    game: str, db: AsyncSession = Depends(get_db)
) -> Sequence[LeaguesOut | LeagueParentsOut]:
    """
    Calls functionality to return all leagues related to the provided game.

    ::param game the game string for the desired game's leagues
    ::param db the asynchronous db session

    ::return the response model containing all league information related to the game
    """

    leagues = await get_leagues(game, db)
    league_parents = await get_league_parents(game, db)

    return league_nesting(leagues, league_parents)


@router.get("/lans/{game}", response_model=list[LansOut])
async def lans(game: str, db: AsyncSession = Depends(get_db)) -> Sequence[LansOut]:
    """
    Calls functionality to return all lans related to the provided game.

    ::param game the game string for the desired game's lans
    ::param db the asynchronous db session

    ::return the reponse model containing all lan information related to the game
    """

    return await get_lans(game, db)


@router.get("/all_lans", response_model=list[LansOut])
async def all_lans(db: AsyncSession = Depends(get_db)) -> Sequence[LansOut]:
    """
    Calls functionality to return all lans but Past and Cancelled Events.

    ::param db the asynchronous db session

    ::return the reponse model containing those lans
    """

    return await get_all_lans(db)


@router.get("/listed", response_model=OwnListingsOut)
async def own_listed_events(
    only: ListedGroup | None = None,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=50),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> OwnListingsOut:
    """
    The signed in account's own listed events, a page at a time: current ones, then Past and
    Cancelled ones. The hosted ones are at GET /brackets/hosting.

    ::param only current ones, or finished ones: Past and Cancelled. Both if left out
    ::param cursor the previous page's nextCursor, for the same `only`
    """

    return await own_listings(claims["sub"], db, only=only, cursor=cursor, limit=limit)


@router.get("/listed/tournaments/{game}", response_model=list[ListedTournamentOut])
async def current_listed_tournaments(
    game: str, db: AsyncSession = Depends(get_db)
) -> list[ListedTournamentOut]:
    """
    A game's listed tournaments but Past and Cancelled Events, soonest first. The hosted ones are at
    GET /brackets/discover.

    ::param game the game's name, such as "Call of Duty"
    """

    return await listed_tournaments(game, db)


# Not under /users/profiles/{public_id}/events: the live site already calls that, gets a 404, and
# would add an answer to the hosted events it lists itself.
@router.get("/by-host/{public_id}", response_model=ProfileEventsOut)
async def host_profile_events(
    public_id: str,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
) -> ProfileEventsOut:
    """
    What a profile is shown as the host of, a page at a time: hosted and listed events, League Parents
    and listed platforms. Current ones first, then Past Events. Cancelled Events are left out, and so
    are the divisions a League Parent in the list has on its own page.

    ::param public_id the host profile's (404 if there is none)
    ::param cursor the previous page's nextCursor
    """

    return await profile_events(public_id, db, cursor=cursor, limit=limit)


@router.get("/lans/{path}/information", response_model=LanInformationOut)
async def lan_information(path: str, db: AsyncSession = Depends(get_db)) -> LanInformationOut:
    """
    GET route to get a lan's information, listed or hosted.

    ::param path the string containing the frontend path slug
    ::param db the Asynchronous Session depending on the local session to acquire the db object

    ::return the lan's information page (404 if there is none)
    """

    return await lan_information_page(path, db)


@router.get("/tournaments/{path}/information", response_model=TournamentOut)
async def tournament_information(path: str, db: AsyncSession = Depends(get_db)) -> TournamentOut:
    """
    A tournament's information page, listed or hosted. 404 for an unknown one or a scraped one.
    """

    return await tournament_information_page(path, db)


@router.get("/lans/{path}/bracket", response_model=LanBracketOut | None)
async def lan_bracket(path: str, db: AsyncSession = Depends(get_db)) -> LanBracketOut | None:
    """
    The LAN's published bracket for its page's "View bracket" link, or null until it's published.
    404 for an unknown LAN.
    """

    return await published_bracket(path, db)


@router.get("/wagers/{game}", response_model=list[WagersOut])
async def wagers(game: str, db: AsyncSession = Depends(get_db)) -> Sequence[WagerEvents]:
    """
    Calls functionality to return all wagers related to the provided game.

    ::param game the game string for the desired game's wagers
    ::param db the asynchronous db session

    ::return the response model containing all wager information related to the game
    """

    return await get_wagers(game, db)


@router.get("/head-to-head/{game}", response_model=list[XpsOut])
async def xps(game: str, db: AsyncSession = Depends(get_db)) -> Sequence[XpEvents]:
    """
    Calls functionality to return all xps related to the provided game.

    ::param game the game string for the desired game's xps
    ::param db the asynchronous db session

    ::return the response model containing all xp information related to the game
    """

    return await get_xps(game, db)


@router.get("/{event_type}/{game}/{path}", response_model=EventModel)
async def event_information_by_path(
    event_type: str, game: str, path: str, db: AsyncSession = Depends(get_db)
) -> EventUnion:
    """
    GET request to get an event's information by its path.

    ::param event_type the string indicating the evetn's type
    ::param game the string indicating what game the event is under
    ::param path the string indicating the frontend path slug
    ::param db the Asynchronous Session depending on the local session to acquire the db object

    ::return an event validated by the EventModel schema union
    """

    return await get_event_by_path(event_type, game, path, db)


@router.get(
    "/{game}/verified",
    response_model=dict[str, list[LeaguesOut | LeagueParentsOut | WagersOut | XpsOut | LansOut]],
)
async def verified_events(
    game: str,
    db: AsyncSession = Depends(get_db),
    cache: VerifiedEventsCache = Depends(get_verified_cache),
) -> VerifiedEvents:
    """
    GET route to fetch all verified events for a specific game.

    ::param game the string containing the game to lookup
    ::param db the Asynchronous Session depending on the local session to acquire the db object
    ::param cache the TTL cache depending on the local session

    ::return a dictionary containing a key showing the event type where its value is a list of events under that type validated by their respective schema
    """

    return await get_verified_events(game, db, cache)


@router.get(
    "/{event_type}/verified/event/type",
    response_model=dict[str, list[LeaguesOut | LeagueParentsOut | WagersOut | XpsOut | LansOut]],
)
async def verified_events_type(
    event_type: str,
    db: AsyncSession = Depends(get_db),
    cache: VerifiedEventsCache = Depends(get_verified_cache),
) -> VerifiedEvents:
    """
    GET route to fetch all verified events for a specific event type.

    ::param event_type the string containing the table to query
    ::param db the Asynchronous Session depending on the local session to acquire the db object
    ::param cache the TTL cache depending on the local session

    ::return a dictionary containing a key showing the event type where its value is a list of events under that type validated by their respective schema
    """

    return await get_verified_events_type(event_type, db, cache)


@router.post("/{event_id}/cancel", response_model=CancelledEvent)
@limiter.limit(MODERATE)
async def cancel_event(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> CancelledEvent:
    """
    The event's owner cancels it, listed or hosted, with everything in it. Every entry fee and the
    guaranteed prize are refunded. Final. A listed event can only be cancelled before it starts.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await cancel_as_owner(claims["sub"], event_id, db, after_commit)


@router.get("/{event_id}/address", response_model=EventAddressOut)
async def event_address(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> EventAddressView:
    """
    The address an event's host typed and the match they picked, for its owner, its event admins
    and uSync staff. Everyone else gets a 404, and public responses only have the city and state
    and the pin.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await published_address(claims["sub"], event_id, db)


@router.put("/{event_id}/address", response_model=EventAddressOut)
@limiter.limit(STRICT_ADDRESS_SEARCH)
async def change_event_address(
    request: Request,
    response: Response,
    event_id: str,
    body: AddressPickIn,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> EventAddressView:
    """
    Changes a published LAN's or convention's address to the match picked for it, for those who can
    change its images. The match is looked up again, and the pin, city and state, and timezone all
    follow it. The start stays the same local time: 7 PM stays 7 PM. Everyone entered in a hosted
    LAN is told. Once a LAN has started, only uSync staff can move it to another timezone, and only
    a listed one: a 409 otherwise. A 422 means the match isn't found any more, or that in its
    timezone the start has already passed, and a 503 that the search is down: all leave the event as
    it was.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await change_address(claims["sub"], event_id, body, db, after_commit)


@router.patch("/{event_id}", response_model=PublishedEventOut)
@limiter.limit(STRICT_ADDRESS_SEARCH)
async def edit_listed_event(
    request: Request,
    response: Response,
    event_id: str,
    body: SentListingEdit,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> PublishedEventView:
    """
    Changes a listed LAN, convention, tournament or league, for its owner until it's over, and for
    uSync staff at any stage but cancelled. Everyone else gets a 404. A field that isn't sent stays as it is, and
    null empties it. A 422 lists every problem in `errors`, each with the field it's on, and changes
    nothing.

    Only staff can set `verified` (of an event with no host), `seoTitle`, `seoDescription` and
    `leagueParent`, and only they can move the start once the event has begun, or to a time that has passed. The game and
    team size can't change once uSync staff have built a LAN's bracket. A league without an owner that
    moves into a League Parent gets the parent's.

    A league has a `startDate` instead of `startsAt`. Between seasons, its owner can't change what
    would bring last season's start back, such as a later `endDate`, without the next `startDate`.

    To move a LAN, send `address` with the `reference` of the match picked for it, or with its
    `city`, `state` and `timezone`. The start stays the same local time: 7 PM stays 7 PM, unless
    `startsAt` is sent too, even if it's the same moment as before. A 409 if the LAN has started and
    anyone but staff moves it to another timezone.
    503 if the address search is down.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await edit_listing(claims["sub"], event_id, body, db, openai, after_commit)


@router.get("/{event_id}/listing", response_model=OwnListingToEditOut)
async def own_listed_event(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> OwnListingToEditOut:
    """
    A listed event as it is now, for its owner to change with PATCH /events/{event_id}: its fields,
    its own images, how many passes people have paid for, and what can't be changed. A field can
    have an older value that's refused if it's sent back, so send only what changes. 404 for anyone
    but its owner, and a 409 that says why for an event that's over, cancelled or hosted.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await own_listing_to_edit(claims["sub"], event_id, db)


@router.get("/{event_id}/conversion", response_model=ConversionStartOut)
async def conversion_starting_values(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> ConversionStartView:
    """
    What the listing already says, for its owner's Convert to Hosted form to start with. Null where
    it doesn't say, or for a host profile that isn't one of the owner's. The prize is the one
    advertised, for reference. Refused, with the same status and message, if the event can't
    convert. Changes nothing.

    ::param event_id the event's own id
    """

    return await conversion_start(claims["sub"], event_id, db)


@router.post("/{event_id}/convert", response_model=ConvertedEventOut)
@limiter.limit(MODERATE)
async def convert_event(
    request: Request,
    response: Response,
    event_id: str,
    body: SentConversionForm,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> ConvertedEventView:
    """
    The owner of a listed event that hasn't started converts it to hosted, for good. It keeps its
    id, path, name, description, start time and game, and registration opens right away. A
    guaranteed prize is taken from the owner's wallet: a short or frozen one is a 409. A field left
    out is never filled in from the listing. A 422 lists every problem in `errors`, each with
    the field it's on, and leaves the event listed as it was.

    ::param event_id the event's own id
    """

    return await convert_to_hosted(claims["sub"], event_id, body, db, after_commit)


@router.post("/{event_id}/bracket", response_model=CreatedLanBracketOut, status_code=201)
@limiter.limit(MODERATE)
async def create_lan_bracket(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    body: StaffPassBracketCreate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> CreatedLanBracketOut:
    """
    The owner of a listed LAN that sells team passes creates its bracket, with the settings uSync
    staff have. The LAN starts when its bracket does, so a different start is refused where its
    owner couldn't move it: 409 once it has started, 422 if the new one has passed.

    ::param event_id the LAN's own id
    """

    created = await create_listed_bracket(claims["sub"], event_id, body, db, after_commit)
    return CreatedLanBracketOut(public_id=created.public_id)


@router.put("/{event_id}/images/{image}", response_model=OwnImagesOut)
@limiter.limit(STRICT_IMAGE_UPLOAD)
async def upload_event_image(
    request: Request,
    response: Response,
    event_id: str,
    image: EventImage,
    file: UploadFile = File(...),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> OwnImagesOut:
    """
    Uploads or replaces a published event's Banner or Header Image, as on a Draft Event. A listed
    event's owner can, until it's over, and uSync staff can even then. A hosted event's owner, event
    admins and uSync staff can, until it has paid out. Nobody can once it's cancelled. Returns both of
    the event's own images.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await upload_image(claims["sub"], event_id, image, file, db, openai, after_commit)


@router.delete("/{event_id}/images/{image}", response_model=OwnImagesOut)
@limiter.limit(MODERATE)
async def remove_event_image(
    request: Request,
    response: Response,
    event_id: str,
    image: EventImage,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> OwnImagesOut:
    """
    Removes the image, so uSync's default shows instead, for those who can upload one. Returns both
    of the event's own images.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await remove_image(claims["sub"], event_id, image, db, after_commit)


@router.delete("/{event_id}", status_code=204)
async def delete_event(
    event_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> None:
    """
    Deletes an event that never held money, listed or hosted, with everything in it. Its owner has
    to cancel it first, before it starts or goes Live. uSync staff can delete it at any stage,
    audit logged.

    ::param event_id the event's own id, or a hosted event's public id. The public id of a listed
        LAN's bracket is Not Found here: DELETE /brackets/{event_id} deletes only that bracket
    """

    await delete_whole_event(claims, event_id, db, after_commit)


### NOTE: Need to modify verify sitemap token to be a general verify token function - will do when we setup the full invalidation for events.
@router.post("/{game}/verified/invalidate", response_model=None)
@limiter.exempt  # type: ignore[untyped-decorator]  # slowapi ships it without types
async def invalidate_verified_events(
    game: str,
    cache: VerifiedEventsCache = Depends(get_verified_cache),
    _: None = Depends(verify_sitemap_token),
) -> dict[str, str]:
    """
    POST route to invalidate the verified events when new verified events are posted.

    ::param game the string containing the game to invalidate
    ::param cache the TTL cache depending on the local session
    ::param _ the token verification depending on the local session
    """

    await invalidate_verified_events_cache(cache, game)

    return {"status": "invalidated"}


### NOTE: Need to modify verify sitemap token to be a general verify token function - will do when we setup the full invalidation for events.
@router.post("/{event_type}/verified/invalidate/event-type", response_model=None)
@limiter.exempt  # type: ignore[untyped-decorator]  # slowapi ships it without types
async def invalidate_verified_events_type(
    event_type: str,
    cache: VerifiedEventsCache = Depends(get_verified_cache),
    _: None = Depends(verify_sitemap_token),
) -> dict[str, str]:
    """
    POST route to invalidate the verified events by event type when new verified events are posted.

    ::param event_type the string containing the event type to invalidate
    ::param cache the TTL cache depending on the local session
    ::param _ the token verification depending on the local session
    """

    await invalidate_verified_events_type_cache(cache, event_type)

    return {"status": "invalidated"}
