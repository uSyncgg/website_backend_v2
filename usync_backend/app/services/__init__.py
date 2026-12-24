import os
from typing import Literal, get_args

BASE_URL = "https://www.usync.gg"

STRIPE_PAYMENT_METHOD_TYPES = ["card", "link", "cashapp"]
STRIPE_CURRENCY = "usd"

GAMES = ["Call of Duty", "CS2", "Halo", "League of Legends", "Valorant", "Rocket League", "Warzone"]

EVENT_TYPES = ["league_events", "wager_events", "lan_events", "xp_events"]

PLATFORM_FEE_PERCENT = 5

# Wallet deposits: at least $5, plus a fee on top, and at most $1,000 in any 24 hours (pending
# and succeeded deposits both count). Unpaid deposits are canceled after DEPOSIT_HOLD_MINUTES.
# Fee: deposits up to DEPOSIT_FEE_SMALL_MAX_CENTS pay 3% + 30c; larger ones pay 5% (both give 75c at $15).
DEPOSIT_MIN_CENTS = 500
DEPOSIT_FEE_SMALL_MAX_CENTS = 1500
DEPOSIT_FEE_SMALL_PERCENT = 3
DEPOSIT_FEE_SMALL_FLAT_CENTS = 30
DEPOSIT_FEE_PERCENT = 5
DEPOSIT_DAILY_LIMIT_CENTS = 100_000
DEPOSIT_HOLD_MINUTES = 30
# Withdrawals: any amount of Earnings from $1, or all of them (the only option below $1).
WITHDRAWAL_MIN_CENTS = 100
# Where manual credits/debits, deposit refunds and withdrawal requests are reported (each one is also in the audit log).
MONEY_ALERT_EMAIL = os.getenv("MONEY_ALERT_EMAIL", "contact@usync.gg")
# Pass order statuses. The column has no database constraint, so the API enforces this set. A
# chargeback is "refunded".
PassOrderStatus = Literal["pending", "paid", "payment_failed", "canceled", "expired", "refunded"]
PASS_ORDER_STATUSES: tuple[PassOrderStatus, ...] = get_args(PassOrderStatus)

# Unpaid pass orders hold their pass slot (a pass hold) for this long, then the background sweeper releases it.
PASS_HOLD_MINUTES = 30
HOLD_SWEEP_INTERVAL_SECONDS = 120

STRIPE_LIVE_MODE = os.getenv("STRIPE_LIVE_MODE", "false").lower() == "true"

STRIPE_SECRET_KEY_VARIABLE = "STRIPE_KEY" if STRIPE_LIVE_MODE else "STRIPE_TEST_KEY"
STRIPE_WEBHOOK_SECRET_VARIABLE = (
    "STRIPE_LIVE_WEBHOOK_KEY" if STRIPE_LIVE_MODE else "STRIPE_TEST_WEBHOOK_KEY"
)
# Never blank while the app runs: startup checks both (main.py).
STRIPE_SECRET_KEY = os.getenv(STRIPE_SECRET_KEY_VARIABLE, "")
STRIPE_WEBHOOK_SECRET = os.getenv(STRIPE_WEBHOOK_SECRET_VARIABLE, "")
