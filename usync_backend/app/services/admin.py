from datetime import UTC, datetime
from typing import Literal, TypedDict

from sqlalchemy import case, func, literal, select, text, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.games import Games
from app.models.host_data import Events, LeagueParentEvents, WagerEvents, XpEvents
from app.schemas.admin import (
    AdminAccount,
    AdminAccountsOut,
    AdminAnalyticsOut,
    AdminEvent,
    AdminEventsOut,
    GameInterest,
    RoleTotals,
    SignupDay,
)
from app.services import event_lifecycle as lifecycle
from app.services.listed_lans import CONVENTIONS

# Read-only queries behind the admin dashboard. Every function here only SELECTs and runs
# on get_readonly_db, whose transaction Postgres keeps READ ONLY.

# The one definition of an account's roles and completeness, shared by the Overview totals and
# the Accounts tab so the two always agree. Starts from auth.users (every sign-up; users has no
# created_at and only exists once sign-up finishes). A role counts only when its profile has
# its player/host/venue details. Unfinished means no users row, no profile, or a profile
# missing its details.
ACCOUNT_SUMMARY_CTES = """
    profile_summary AS (
        SELECT p.account_id,
               bool_or(p.type = 'player' AND pl.profile_id IS NOT NULL) AS is_player,
               bool_or(p.type = 'host' AND h.profile_id IS NOT NULL) AS is_host,
               bool_or(p.type = 'venue' AND v.profile_id IS NOT NULL) AS is_venue,
               bool_and(CASE p.type
                   WHEN 'player' THEN pl.profile_id IS NOT NULL
                   WHEN 'host' THEN h.profile_id IS NOT NULL
                   ELSE v.profile_id IS NOT NULL
               END) AS all_complete
        FROM profiles p
        LEFT JOIN players pl ON pl.profile_id = p.id
        LEFT JOIN hosts h ON h.profile_id = p.id
        LEFT JOIN venues v ON v.profile_id = p.id
        GROUP BY p.account_id
    ),
    account_summary AS (
        SELECT a.id, a.created_at, coalesce(u.email, a.email) AS email,
               coalesce(s.is_player, false) AS is_player,
               coalesce(s.is_host, false) AS is_host,
               coalesce(s.is_venue, false) AS is_venue,
               (u.id IS NOT NULL AND coalesce(s.all_complete, false)) AS profile_complete
        FROM auth.users a
        LEFT JOIN users u ON u.id = a.id
        LEFT JOIN profile_summary s ON s.account_id = a.id
    )
"""

# The profile the dashboard names an account by: its default, else its oldest. Username and
# public_id come from the one row, so a username's link always opens the profile it names.
SHOWN_PROFILE_CTE = """
    shown_profile AS (
        SELECT DISTINCT ON (p.account_id) p.account_id, p.username, p.public_id
        FROM profiles p
        LEFT JOIN users u ON u.id = p.account_id
        ORDER BY p.account_id, (p.id = u.default_profile_id) IS TRUE DESC, p.created_at
    )
"""

SIGNUPS_SQL = text(f"""
    WITH {ACCOUNT_SUMMARY_CTES}
    SELECT (created_at AT TIME ZONE 'America/New_York')::date AS date,
           count(*) AS total,
           count(*) FILTER (WHERE NOT profile_complete) AS unfinished,
           count(*) FILTER (WHERE is_player) AS players,
           count(*) FILTER (WHERE is_host) AS hosts,
           count(*) FILTER (WHERE is_venue) AS venues
    FROM account_summary
    GROUP BY 1
    ORDER BY 1
""")

# How many profiles list each game right now. DISTINCT counts a profile once per game even if
# its array repeats one.
GAMES_SQL = text("""
    SELECT 'players' AS audience, g AS game, count(DISTINCT pl.profile_id) AS n
    FROM players pl, unnest(pl.games) AS g
    GROUP BY g
    UNION ALL
    SELECT 'hosts', g, count(DISTINCT h.profile_id)
    FROM hosts h, unnest(h.games) AS g
    GROUP BY g
""")

# Each CTE below returns one row per account, so joining them can't multiply rows. Every kind of
# data is grouped in one pass instead of being looked up separately for each account.
# Links merge the profile_links rows and the player profile's game platforms.
ACCOUNTS_SQL = text(f"""
    WITH {ACCOUNT_SUMMARY_CTES}, {SHOWN_PROFILE_CTE},
    game_summary AS (
        SELECT account_id, array_agg(DISTINCT game) AS games
        FROM (
            SELECT p.account_id, g AS game
            FROM profiles p JOIN players pl ON pl.profile_id = p.id, unnest(pl.games) AS g
            UNION ALL
            SELECT p.account_id, g
            FROM profiles p JOIN hosts h ON h.profile_id = p.id, unnest(h.games) AS g
        ) all_games
        GROUP BY account_id
    ),
    link_summary AS (
        SELECT account_id, jsonb_object_agg(platform, handle) AS linked
        FROM (
            SELECT DISTINCT ON (account_id, platform) account_id, platform, handle
            FROM (
                SELECT l.account_id, l.platform::text AS platform, l.handle FROM profile_links l
                UNION ALL
                SELECT p.account_id, v.platform, v.handle
                FROM profiles p
                JOIN players pl ON pl.profile_id = p.id
                CROSS JOIN LATERAL (VALUES ('battlenet', pl.battlenet), ('activision', pl.activision),
                                           ('steam', pl.steam), ('riot', pl.riot)) AS v(platform, handle)
                WHERE v.handle IS NOT NULL AND v.handle <> ''
            ) all_links
            ORDER BY account_id, platform
        ) one_per_platform
        GROUP BY account_id
    )
    SELECT s.id, s.created_at, s.email,
           sp.username, sp.public_id,
           s.is_player, s.is_host, s.is_venue, s.profile_complete,
           coalesce(g.games, '{{}}') AS games,
           coalesce(l.linked, '{{}}'::jsonb) AS linked
    FROM account_summary s
    LEFT JOIN shown_profile sp ON sp.account_id = s.id
    LEFT JOIN game_summary g ON g.account_id = s.id
    LEFT JOIN link_summary l ON l.account_id = s.id
    ORDER BY s.created_at DESC
""")


async def get_admin_analytics(db: AsyncSession) -> AdminAnalyticsOut:
    """
    Account totals, sign-ups per day, and the games listed on profiles.

    ::param db the read-only database session

    ::return the analytics
    """

    signups = [dict(row) for row in (await db.execute(SIGNUPS_SQL)).mappings()]
    totals: dict[str, int] = {
        key: sum(day[key] for day in signups)
        for key in ("total", "unfinished", "players", "hosts", "venues")
    }

    games: dict[str, dict[str, int]] = {"players": {}, "hosts": {}}
    for row in (await db.execute(GAMES_SQL)).mappings():
        games[row["audience"]][row["game"]] = row["n"]

    return AdminAnalyticsOut(
        generated_at=datetime.now(UTC),
        totals=RoleTotals(**totals),
        signups=[SignupDay.model_validate(day) for day in signups],
        games=GameInterest(**games),
    )


async def get_admin_events(db: AsyncSession) -> AdminEventsOut:
    """
    Every event listing but Past Events, most recently updated first.

    ::param db the read-only database session

    ::return the events
    """

    listed_events = (
        select(
            Events.id,
            Events.name,
            case((Events.event_type == "lan", "LAN"), else_="LEAGUE").label("event_type"),
            func.coalesce(Games.name, CONVENTIONS).label("game"),
            Events.path,
            Events.is_verified.label("verified"),
            Events.updated_at,
            Events.user_id.is_not(None).label("host_owned"),
        )
        .outerjoin(Events.game)
        .where(
            Events.hosting == "listed",
            Events.event_type.in_(("lan", "league")),
            ~lifecycle.past_event_clause(),
        )
    )
    # Not events, so they have no stage and are always shown.
    others = [
        select(
            Events.id,
            table.name,
            literal(event_type),
            table.game,
            table.path,
            table.is_verified,
            table.updated_at,
            Events.user_id.is_not(None),
        ).join(Events, Events.id == table_id)
        for table, table_id, event_type in (
            (LeagueParentEvents, LeagueParentEvents.id, "LEAGUE_GROUP"),
            (WagerEvents, WagerEvents.event_id, "WAGER"),
            (XpEvents, XpEvents.event_id, "XP"),
        )
    ]
    listings = union_all(listed_events, *others).subquery()
    rows = await db.execute(select(listings).order_by(listings.c.updated_at.desc()))
    events = [
        AdminEvent.model_validate(dict(row) | {"status": "approved"}) for row in rows.mappings()
    ]

    return AdminEventsOut(generated_at=datetime.now(UTC), events=events)


async def get_admin_accounts(db: AsyncSession) -> AdminAccountsOut:
    """
    Every account with its roles, profile status, games and linked platforms.

    ::param db the read-only database session

    ::return the accounts
    """

    accounts = [
        AdminAccount.model_validate(dict(row))
        for row in (await db.execute(ACCOUNTS_SQL)).mappings()
    ]

    return AdminAccountsOut(generated_at=datetime.now(UTC), accounts=accounts)


# Every wallet with its three balances, for the Finance tab's Wallets table and the Accounts
# tab's money columns (money admins only). One grouped read of ledger_accounts, whose
# balance_cents the ledger triggers keep in step with the lines. account_id is NULL once the
# account was deleted.
WALLETS_SQL = text(f"""
    WITH {SHOWN_PROFILE_CTE},
    balances AS (
        SELECT w.id, w.account_id, w.frozen_at,
               coalesce(sum(la.balance_cents) FILTER (WHERE la.type = 'wallet_deposited'), 0)::bigint AS deposited_cents,
               coalesce(sum(la.balance_cents) FILTER (WHERE la.type = 'wallet_earnings'), 0)::bigint AS earnings_cents,
               coalesce(sum(la.balance_cents) FILTER (WHERE la.type = 'wallet_pending_withdrawal'), 0)::bigint AS pending_cents
        FROM wallets w
        LEFT JOIN ledger_accounts la ON la.wallet_id = w.id
        GROUP BY w.id
    )
    SELECT b.account_id, b.frozen_at, b.deposited_cents, b.earnings_cents, b.pending_cents,
           u.email, sp.username, sp.public_id
    FROM balances b
    LEFT JOIN users u ON u.id = b.account_id
    LEFT JOIN shown_profile sp ON sp.account_id = b.account_id
    ORDER BY b.earnings_cents DESC, b.deposited_cents DESC
""")

MONEY_FIELDS: tuple[Literal["depositedCents", "earningsCents", "pendingWithdrawalCents"], ...] = (
    "depositedCents",
    "earningsCents",
    "pendingWithdrawalCents",
)


class WalletMoney(TypedDict):
    depositedCents: int
    earningsCents: int
    pendingWithdrawalCents: int


class AccountWallet(WalletMoney):
    accountId: str
    username: str | None
    publicId: str | None
    email: str | None
    frozen: bool


class DeletedWallets(WalletMoney):
    walletCount: int


class WalletSummary(TypedDict):
    generatedAt: str
    items: list[AccountWallet]
    totals: WalletMoney
    deletedAccounts: DeletedWallets


async def get_admin_wallets(db: AsyncSession) -> WalletSummary:
    """
    Every account's wallet, and totals over every wallet. Wallets of deleted accounts aren't
    listed but are counted in the totals, and reported on their own when they hold anything:
    deletion is refused while a wallet holds money, so a non-zero one needs looking into.

    ::param db the read-only database session

    ::return a dict matching AdminWalletSummaryOut
    """

    items: list[AccountWallet] = []
    totals: WalletMoney = {"depositedCents": 0, "earningsCents": 0, "pendingWithdrawalCents": 0}
    deleted: DeletedWallets = {
        "walletCount": 0,
        "depositedCents": 0,
        "earningsCents": 0,
        "pendingWithdrawalCents": 0,
    }
    for row in (await db.execute(WALLETS_SQL)).mappings():
        money: WalletMoney = {
            "depositedCents": row["deposited_cents"],
            "earningsCents": row["earnings_cents"],
            "pendingWithdrawalCents": row["pending_cents"],
        }
        for key in MONEY_FIELDS:
            totals[key] += money[key]
        if row["account_id"] is not None:
            items.append(
                {
                    "accountId": str(row["account_id"]),
                    "username": row["username"],
                    "publicId": row["public_id"],
                    "email": row["email"],
                    **money,
                    "frozen": row["frozen_at"] is not None,
                }
            )
        elif any(money.values()):
            deleted["walletCount"] += 1
            for key in MONEY_FIELDS:
                deleted[key] += money[key]

    return {
        "generatedAt": datetime.now(UTC).isoformat(),
        "items": items,
        "totals": totals,
        "deletedAccounts": deleted,
    }
