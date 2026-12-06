from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from stripe import StripeClient

from app.core.dependencies import LoginClaims, get_db, get_stripe_client, verify_supabase_jwt
from app.core.limiter import MODERATE, STRICT_PAYMENT, limiter
from app.schemas.wallet import (
    AutoPayIn,
    DepositIn,
    DepositStartOut,
    WalletHistoryOut,
    WalletOut,
    WithdrawalIn,
)
from app.services import event_money, withdrawals
from app.services import wallet as svc

# The signed in account's own wallet. Nobody else's is ever readable here.
router = APIRouter(prefix="/wallet", tags=["Wallet"])


@router.get("", response_model=WalletOut)
@limiter.limit(MODERATE)
async def myWallet(
    request: Request,
    response: Response,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.WalletView:
    return await svc.my_wallet(claims["sub"], db)


@router.get("/history", response_model=WalletHistoryOut)
@limiter.limit(MODERATE)
async def walletHistory(
    request: Request,
    response: Response,
    before: int | None = Query(default=None),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.WalletHistory:
    return await svc.history(claims["sub"], db, before)


@router.post("/deposits", response_model=DepositStartOut)
@limiter.limit(STRICT_PAYMENT)
async def startDeposit(
    request: Request,
    response: Response,
    body: DepositIn,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    stripeClient: StripeClient = Depends(get_stripe_client),
) -> svc.StartedDeposit:
    """
    Starts a deposit: returns the PaymentIntent's client secret for the Payment Element. The
    wallet is credited by Stripe's webhook, not by this call.
    """

    return await svc.start_deposit(
        claims["sub"], body.amount_cents, body.idempotency_key, db, stripeClient
    )


@router.put("/auto-pay", response_model=WalletOut)
@limiter.limit(MODERATE)
async def setAutoPay(
    request: Request,
    response: Response,
    body: AutoPayIn,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.WalletView:
    """
    Turns Auto-Pay on for 7, 30 or 90 days (team captains can then take this account's entry
    fees when they sign the team up), or off with 0.
    """

    await event_money.set_auto_pay(claims["sub"], body.days, db)
    return await svc.my_wallet(claims["sub"], db)


@router.post("/withdrawals", response_model=WalletOut)
@limiter.limit(STRICT_PAYMENT)
async def requestWithdrawal(
    request: Request,
    response: Response,
    body: WithdrawalIn,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> svc.WalletView:
    """
    Asks to withdraw an amount of Earnings (at least $1), or all of them: the money moves to
    Pending Withdrawal until uSync staff send it or return it. One pending withdrawal at a time.
    """

    return await withdrawals.request_withdrawal(
        claims["sub"], body.amount_cents, body.all, body.idempotency_key, db
    )
