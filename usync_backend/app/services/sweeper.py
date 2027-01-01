import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, text

from app.core.db import AsyncSessionLocal
from app.core.results import affected_rows
from app.core.supabase import connect_supabase
from app.models.teams import TeamInvites
from app.services import (
    event_drafts,
    event_images,
    event_issues,
    event_money,
    match_chats,
    matches,
    payouts,
    proof_pictures,
)
from app.services.notifications import delete_old_read

logger = logging.getLogger(__name__)

# The bracket background job, once a minute:
# - one-sided reports nobody answered for 5 minutes, and ready matches nobody has reported for an
#   hour (a week in leagues), go in the admin queue;
# - admin queue claims older than 10 minutes go back to open, and queue items whose match now has
#   a result close themselves;
# - read notifications older than 90 days, and answered team invites older than 90 days, are
#   deleted;
# - proof pictures of event claims reviewed more than 90 days ago are deleted;
# - draft events nobody has edited for 30 days are deleted, then their images;
# - events with money that reach their start time short of their minimum entrants are cancelled
#   and everyone is refunded (each event row-locked with SKIP LOCKED, so a request working on it
#   isn't waited on; the next tick picks it up);
# - events with money whose standings have stood for 24 hours with nothing open in their admin
#   queue are paid out (app.services.payouts; also SKIP LOCKED). A payout that can't be made is
#   held, uSync is emailed after the commit, and it's tried again 24 hours later.
# - match chats are warned 2 minutes before they close and closed once their dispute window and
#   grace period are over (app.services.match_chats).
#
# Each run takes a transaction-level advisory lock first, so with several workers (or several
# servers) only one does the work each minute; the others skip that tick.

SWEEP_INTERVAL_SECONDS = 60
INVITE_RETENTION_DAYS = 90
LOCK_KEY = 74_512_001  # any fixed number unique to this job


async def sweep_once() -> None:
    async with AsyncSessionLocal() as db:
        got_lock = (
            await db.execute(select(text(f"pg_try_advisory_xact_lock({LOCK_KEY})")))
        ).scalar()
        if not got_lock:
            return
        raised = await matches.flag_one_sided_reports(db)
        stalled = await matches.flag_stalled_matches(db)
        cancelled = await event_money.auto_cancel_due(db)
        paid, held = await payouts.pay_out_due(db)
        await event_issues.housekeep(db)
        chats_closed = await match_chats.sweep(db)
        removed = await delete_old_read(db)
        drafts = await event_drafts.delete_expired(db)
        cutoff = datetime.now(UTC) - timedelta(days=INVITE_RETENTION_DAYS)
        invites = affected_rows(
            await db.execute(
                delete(TeamInvites)
                .where(TeamInvites.status != "pending")
                .where(TeamInvites.responded_at < cutoff)
            )
        )
        await db.commit()
        await payouts.alert_held(held)
        if drafts.files:
            await event_images.delete_files(drafts.files, await connect_supabase())
        proofs = await proof_pictures.delete_due(db)
        if proofs:
            logger.info("Bracket sweep: %s proof pictures deleted.", proofs)
        if chats_closed:
            logger.info("Bracket sweep: %s match chats closed.", chats_closed)
        if raised or stalled or removed or invites or drafts.total or cancelled or paid:
            logger.info(
                "Bracket sweep: %s one-sided reports and %s stalled matches queued, %s notifications, %s invites and %s draft events deleted, "
                "%s events cancelled below their minimum, %s paid out.",
                raised,
                stalled,
                removed,
                invites,
                drafts.total,
                cancelled,
                paid,
            )


async def run_bracket_sweeper() -> None:
    while True:
        try:
            await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Bracket sweep failed.")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
