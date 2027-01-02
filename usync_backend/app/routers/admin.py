import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from stripe import StripeClient

from app.core.dependencies import (
    AfterCommit,
    LoginClaims,
    get_after_commit,
    get_db,
    get_readonly_db,
    get_stripe_client,
    require_admin,
    require_money_admin,
)
from app.core.limiter import MODERATE, STRICT_ADDRESS_SEARCH, limiter
from app.schemas.addresses import AddressMatchesOut, AddressMatchOut, AddressSearchIn
from app.schemas.admin import AdminAccountsOut, AdminAnalyticsOut, AdminEventsOut
from app.schemas.bracket_responses import EventOut
from app.schemas.event_drafts import PublishedEventOut
from app.schemas.listing_edits import FoundListingsOut, ListingSearch, ListingToEditOut
from app.schemas.staff_listings import SentStaffListing
from app.schemas.staff_passes import (
    StaffPassBracket,
    StaffPassBracketCreate,
    StaffPassBracketFormatsOut,
    StaffPassEntrantAdd,
    StaffPassEntrantChange,
    StaffPassEntrantsOut,
    StaffPassEventOut,
    StaffPassEventsOut,
    StaffPlayoffBuild,
    StaffPlayoffCheckOut,
    StaffPlayoffPreviewOut,
)
from app.schemas.wallet import (
    AdminWalletOut,
    AdminWalletSummaryOut,
    AdminWithdrawalOut,
    AdminWithdrawalsOut,
    DepositRefundIn,
    EventCancelIn,
    ManualMoveIn,
    WithdrawalCompleteIn,
    WithdrawalReturnIn,
)
from app.services import PassOrderStatus
from app.services import wallet as wallet_svc
from app.services import withdrawals as withdrawals_svc
from app.services.admin import (
    WalletSummary,
    get_admin_accounts,
    get_admin_analytics,
    get_admin_events,
    get_admin_wallets,
)
from app.services.brackets import (
    HostedEventView,
    build_playoff,
    reset_playoff,
    reset_published_bracket,
)
from app.services.event_cancelling import CancelledEvent, cancel_as_staff
from app.services.event_identity import PublishedEventView
from app.services.finding_listings import find_listings, listing_to_edit
from app.services.listed_brackets import (
    add_entrant,
    change_entrant,
    create_listed_bracket,
    list_entrants,
    remove_entrant,
)
from app.services.lookups import format_options
from app.services.playoff_seeding import check_playoff, playoff_preview
from app.services.staff_listings import post_listing, search_addresses
from app.services.staff_passes import get_pass_event, get_pass_events

# Admin dashboard, admins only (the admins table; every allowed request is in admin_audit_log).
# Reads use a READ ONLY session; the few support actions use a normal one.
router = APIRouter(prefix="/admin", tags=["Admin"])


@router.get("/access", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(MODERATE)
async def adminAccess(
    request: Request, response: Response, claims: LoginClaims = Depends(require_admin)
) -> None:
    """
    204 for admins, 403 for everyone else. The frontend calls this before showing the dashboard.
    """


@router.get("/analytics", response_model=AdminAnalyticsOut)
@limiter.limit(MODERATE)
async def adminAnalytics(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> AdminAnalyticsOut:
    """
    Account totals, daily sign-ups, and the games listed on profiles.
    """

    return await get_admin_analytics(db)


@router.get("/events", response_model=AdminEventsOut)
@limiter.limit(MODERATE)
async def adminEvents(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> AdminEventsOut:
    """
    Every event listing but Past Events, most recently updated first.
    """

    return await get_admin_events(db)


@router.post("/events", response_model=PublishedEventOut, status_code=status.HTTP_201_CREATED)
@limiter.limit(MODERATE)
async def adminPostListing(
    request: Request,
    response: Response,
    body: SentStaffListing,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> PublishedEventView:
    """
    Posts a listed LAN, convention, tournament or league, live at once, with no owner and no host
    profile, except that a league under a League Parent with an owner gets both from it. It can already be underway, but not over. Upload its images afterwards, with
    PUT /events/{event_id}/images/{image}. A 422 lists every problem in `errors`, each with the field
    it's on, and posts nothing; one on `allowDuplicate` names an event with the same name, game and
    type. 503 if the address search is down. Audit logged.
    """

    return await post_listing(claims, body, db, after_commit)


# Before /events/{event_id}, which would take "search" for an id.
@router.get("/events/search", response_model=FoundListingsOut)
@limiter.limit(MODERATE)
async def adminFindListings(
    request: Request,
    response: Response,
    name: Annotated[ListingSearch, Query(description="Any part of the event's name")],
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> FoundListingsOut:
    """
    Up to 50 listed events with this in their name: tournaments, LANs, conventions and leagues, Past
    and Cancelled ones included. The latest to start come first.
    """

    return await find_listings(claims["sub"], name, db)


@router.get("/events/{event_id}", response_model=ListingToEditOut)
@limiter.limit(MODERATE)
async def adminListingToEdit(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> ListingToEditOut:
    """
    A listed event as it is now, in the fields PATCH /events/{event_id} takes, with how many passes
    people have paid for. At any stage, cancelled included. 409 for a hosted event.
    """

    return await listing_to_edit(claims["sub"], event_id, db)


# A POST for the same reason as POST /addresses/search.
@router.post("/addresses/search", response_model=AddressMatchesOut)
@limiter.limit(STRICT_ADDRESS_SEARCH)
async def adminSearchAddresses(
    request: Request,
    response: Response,
    body: AddressSearchIn,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AddressMatchesOut:
    """
    POST /addresses/search for posting a listing: up to 5 matches in the United States and Canada,
    where `state` is the province's two letters.
    """

    matches = await search_addresses(claims["sub"], body.address, db)
    return AddressMatchesOut(matches=[AddressMatchOut.model_validate(match) for match in matches])


@router.get("/accounts", response_model=AdminAccountsOut)
@limiter.limit(MODERATE)
async def adminAccounts(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> AdminAccountsOut:
    """
    Every account, including unfinished sign-ups, with roles, games and linked platforms.
    """

    return await get_admin_accounts(db)


@router.get("/passes/events", response_model=StaffPassEventsOut)
@limiter.limit(MODERATE)
async def staffPassEvents(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> StaffPassEventsOut:
    """
    Every listed LAN that has at least one pass tier and isn't a Past Event.
    """

    return await get_pass_events(db)


@router.get("/passes/events/{event_id}", response_model=StaffPassEventOut)
@limiter.limit(MODERATE)
async def staffPassEvent(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    status_: Annotated[PassOrderStatus, Query(alias="status")] = "paid",
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> StaffPassEventOut:
    """
    One listed LAN's pass page, its pass orders filtered by status (a chargeback is "refunded").
    404 for an unknown event or one with no pass tiers.
    """

    return await get_pass_event(event_id, status_, db)


@router.get("/passes/bracket-formats", response_model=StaffPassBracketFormatsOut)
@limiter.limit(MODERATE)
async def staffListedBracketFormats(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> StaffPassBracketFormatsOut:
    """
    The formats a listed LAN bracket can use, in display order: the hosts' list plus the
    listed-only formats.
    """

    return StaffPassBracketFormatsOut.model_validate(
        {"formats": await format_options(db, include_listed_only=True)}
    )


@router.post(
    "/passes/events/{event_id}/bracket",
    response_model=StaffPassBracket,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(MODERATE)
async def staffCreateListedBracket(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    body: StaffPassBracketCreate,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> StaffPassBracket:
    """
    Creates the bracket for a listed LAN's main event: hosted by the LAN's host, if it has one,
    free and with registration closed. The LAN starts when its bracket does. 409 if the LAN already has
    one, 422 if it would start after the LAN ends.
    """

    return await create_listed_bracket(claims["sub"], event_id, body, db, after_commit)


@router.get("/passes/events/{event_id}/bracket/entrants", response_model=StaffPassEntrantsOut)
@limiter.limit(MODERATE)
async def staffListedBracketEntrants(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> StaffPassEntrantsOut:
    """
    The entrants of a listed LAN's bracket. While it's a draft, they're first reconciled with the
    LAN's paid competitor pass orders (a write, hence the writable session). 404 if the LAN has
    no bracket.
    """

    return (await list_entrants(claims["sub"], event_id, db)).for_staff()


@router.post(
    "/passes/events/{event_id}/bracket/entrants",
    response_model=StaffPassEntrantsOut,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(MODERATE)
async def staffAddListedBracketEntrant(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    body: StaffPassEntrantAdd,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> StaffPassEntrantsOut:
    """
    Adds a team by hand to a listed LAN's draft bracket. Returns the entrant list. 409 if the
    name is taken (ignoring case) or the bracket is published.
    """

    return (await add_entrant(claims["sub"], event_id, body, db)).for_staff()


@router.patch(
    "/passes/events/{event_id}/bracket/entrants/{entrant_id}",
    response_model=StaffPassEntrantsOut,
)
@limiter.limit(MODERATE)
async def staffChangeListedBracketEntrant(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    entrant_id: uuid.UUID,
    body: StaffPassEntrantChange,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> StaffPassEntrantsOut:
    """
    Edits an entrant's name or gamertags (never its pass order), or excludes or includes a pass
    order entrant, while the bracket is a draft. Returns the entrant list.
    """

    return (await change_entrant(claims["sub"], event_id, entrant_id, body, db)).for_staff()


@router.delete(
    "/passes/events/{event_id}/bracket/entrants/{entrant_id}",
    response_model=StaffPassEntrantsOut,
)
@limiter.limit(MODERATE)
async def staffRemoveListedBracketEntrant(
    request: Request,
    response: Response,
    event_id: uuid.UUID,
    entrant_id: uuid.UUID,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> StaffPassEntrantsOut:
    """
    Removes a hand-added entrant while the bracket is a draft (pass order entrants are excluded
    instead). Returns the entrant list.
    """

    return (await remove_entrant(claims["sub"], event_id, entrant_id, db)).for_staff()


@router.delete("/events/{event_id}/bracket", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(MODERATE)
async def adminResetBracket(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> None:
    """
    Support: throws a published bracket away so the host can reseed it, until any match has a
    result. Of a hosted event, hosts can only reset a draft. Audit logged.
    """

    await reset_published_bracket(claims, event_id, db)


@router.get("/events/{event_id}/bracket/playoff", response_model=StaffPlayoffPreviewOut)
@limiter.limit(MODERATE)
async def staffListedBracketPlayoffPreview(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> StaffPlayoffPreviewOut:
    """
    The proposed playoff seeding of a listed LAN's Groups + Double Elimination bracket (by its
    public id), from its final group standings, with every tie the rules can't break. Read-only.
    404 unless it's a listed LAN's bracket; 409 if it has no group stage, isn't published or a
    group match has no result.
    """

    return await playoff_preview(claims["sub"], event_id, db)


@router.post("/events/{event_id}/bracket/playoff/check", response_model=StaffPlayoffCheckOut)
@limiter.limit(MODERATE)
async def staffCheckListedBracketPlayoff(
    request: Request,
    response: Response,
    event_id: str,
    body: StaffPlayoffBuild,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> StaffPlayoffCheckOut:
    """
    The winners round 1 group rematches a playoff seeding staff are settling leads to, without
    building it (the preview warns; building with rematches is allowed). Same refusals as building:
    404 unless it's a listed LAN's bracket; 409 if it has no group stage, isn't published, a group
    match has no result or the playoff bracket is already built; 422 if the seeds differ from the
    proposal anywhere but among tied entrants.
    """

    return await check_playoff(claims["sub"], event_id, body, db)


@router.post("/events/{event_id}/bracket/playoff", response_model=EventOut)
@limiter.limit(MODERATE)
async def staffBuildListedBracketPlayoff(
    request: Request,
    response: Response,
    event_id: str,
    body: StaffPlayoffBuild,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> HostedEventView:
    """
    Builds a listed LAN's Groups + Double Elimination playoff bracket (by its public id) from the
    seeding staff confirmed: the preview's, with tied entrants in the order staff settled them.
    Returns the event. 404 unless it's a listed LAN's bracket; 409 if it has no group stage, isn't
    published, a group match has no result or the playoff bracket is already built; 422 if the
    seeds differ from the proposal anywhere but among tied entrants.
    """

    return await build_playoff(claims["sub"], event_id, body, db)


@router.delete("/events/{event_id}/bracket/playoff", response_model=EventOut)
@limiter.limit(MODERATE)
async def staffResetListedBracketPlayoff(
    request: Request,
    response: Response,
    event_id: str,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> HostedEventView:
    """
    Resets a listed LAN's Groups + Double Elimination playoff bracket (by its public id): deletes
    its playoff seeding and matches, so group results can change and it can be built again.
    Returns the event. 404 unless it's a listed LAN's bracket; 409 if it has no group stage, isn't
    published, the playoff bracket isn't built or a playoff match has a result.
    """

    return await reset_playoff(claims["sub"], event_id, db)


# ---- wallet tools (admins with can_manage_money) ----------------------------------------


@router.post("/events/{event_id}/cancel", response_model=CancelledEvent)
@limiter.limit(MODERATE)
async def adminCancelEvent(
    request: Request,
    response: Response,
    event_id: str,
    body: EventCancelIn,
    claims: LoginClaims = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
) -> CancelledEvent:
    """
    Cancels a listed or hosted event (by its id, or its bracket's public id) with everything in it,
    and refunds every entry fee and the guaranteed prize. Final. Only Money Staff can cancel one that
    held money. Audit logged.
    """

    return await cancel_as_staff(claims, event_id, body.reason, db, after_commit)


@router.get("/wallets/summary", response_model=AdminWalletSummaryOut)
@limiter.limit(MODERATE)
async def adminWalletSummary(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_readonly_db),
) -> WalletSummary:
    """
    Every account's Deposited Funds, Earnings and Pending Withdrawal, with totals over every wallet.
    """

    return await get_admin_wallets(db)


@router.get("/wallets", response_model=AdminWalletOut)
@limiter.limit(MODERATE)
async def adminWallet(
    request: Request,
    response: Response,
    email: str,
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_db),
) -> wallet_svc.AdminWallet:
    """
    One account's wallet (by email) and its last 20 deposits.
    """

    return await wallet_svc.admin_wallet(email, db)


@router.post("/wallets/adjustments", response_model=AdminWalletOut)
@limiter.limit(MODERATE)
async def adminAdjustWallet(
    request: Request,
    response: Response,
    body: ManualMoveIn,
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_db),
) -> wallet_svc.AdminWallet:
    """
    A manual credit or debit of a wallet's Deposited Funds (e.g. a wired guaranteed prize), with
    a reason and a reference. Audit logged and emailed to MONEY_ALERT_EMAIL.
    """

    return await wallet_svc.manual_move(
        claims,
        body.email,
        body.direction,
        body.amount_cents,
        body.reason,
        body.reference,
        body.idempotency_key,
        db,
    )


@router.post("/deposits/{deposit_id}/refund", response_model=AdminWalletOut)
@limiter.limit(MODERATE)
async def adminRefundDeposit(
    request: Request,
    response: Response,
    deposit_id: uuid.UUID,
    body: DepositRefundIn,
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_db),
    stripeClient: StripeClient = Depends(get_stripe_client),
) -> wallet_svc.AdminWallet | wallet_svc.NoWallet:
    """
    Refunds a deposit (amount + fee) to its card, if that much is still in Deposited Funds.
    """

    return await wallet_svc.refund_deposit(claims, deposit_id, body.reason, db, stripeClient)


@router.get("/withdrawals", response_model=AdminWithdrawalsOut)
@limiter.limit(MODERATE)
async def adminWithdrawals(
    request: Request,
    response: Response,
    status_: str = Query(
        default="pending", alias="status", pattern="^(pending|completed|returned)$"
    ),
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_db),
) -> withdrawals_svc.WithdrawalList:
    """
    Withdrawals with this status, oldest first, with each wallet's current Earnings and frozen state.
    """

    return await withdrawals_svc.list_withdrawals(status_, db)


@router.post("/withdrawals/{withdrawal_id}/complete", response_model=AdminWithdrawalOut)
@limiter.limit(MODERATE)
async def adminCompleteWithdrawal(
    request: Request,
    response: Response,
    withdrawal_id: uuid.UUID,
    body: WithdrawalCompleteIn,
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_db),
) -> withdrawals_svc.WithdrawalView:
    """
    The money was sent by hand: it leaves the wallet for good. Refused while the wallet is frozen. Audit logged.
    """

    return await withdrawals_svc.complete_withdrawal(
        claims, withdrawal_id, body.external_reference, db
    )


@router.post("/withdrawals/{withdrawal_id}/return", response_model=AdminWithdrawalOut)
@limiter.limit(MODERATE)
async def adminReturnWithdrawal(
    request: Request,
    response: Response,
    withdrawal_id: uuid.UUID,
    body: WithdrawalReturnIn,
    claims: LoginClaims = Depends(require_money_admin),
    db: AsyncSession = Depends(get_db),
) -> withdrawals_svc.WithdrawalView:
    """
    Not sent: the money goes back to the user's Earnings, with a reason they see. Audit logged.
    """

    return await withdrawals_svc.return_withdrawal(claims, withdrawal_id, body.reason, db)
