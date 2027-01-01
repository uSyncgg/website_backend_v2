"""Let uSync staff review event claims: undone approvals, reasons for the host, and where an owner came from

Revision ID: a4e7c2d95b16
Revises: d7f1a4c86e35
Create Date: 2027-01-01

Home repo spec #176. The one migration for all of it.

events.approved_claim_id is the claim a listing's owner came from. It's empty for an owner who posted
the event. Listed platforms and league parents have a row in `events` too, so they're covered. Deleting
an account deletes its claims, which empties it along with the owner. There's no check that it's only
set with an owner: Postgres empties the two one after the other, and would refuse the first.

reason_for_host is why a claim was rejected, or its approval undone. It's apart from review_note, which
only uSync staff see, so a note can't be sent to a host by mistake.

proof_path is emptied once its picture is deleted, which a waiting claim's never is.

The downgrade makes undone claims rejected, as the old status check has no word for them, and gives
claims without a picture an empty path. Reasons and where owners came from are lost.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a4e7c2d95b16"
down_revision: str | Sequence[str] | None = "d7f1a4c86e35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE public.event_claims
            DROP CONSTRAINT ck_event_claims_status,
            ADD CONSTRAINT ck_event_claims_status
                CHECK (status IN ('pending', 'approved', 'rejected', 'revoked')),
            ADD COLUMN reason_for_host text,
            ALTER COLUMN proof_path DROP NOT NULL,
            ADD CONSTRAINT ck_event_claims_pending_proof
                CHECK (status <> 'pending' OR proof_path IS NOT NULL)
        """
    )
    op.execute(
        """
        ALTER TABLE public.events
            ADD COLUMN approved_claim_id uuid
                CONSTRAINT events_approved_claim_id_fkey
                REFERENCES public.event_claims (id) ON DELETE SET NULL
        """
    )
    op.execute(
        "CREATE INDEX ix_events_approved_claim_id ON public.events (approved_claim_id)"
        " WHERE approved_claim_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE public.events DROP COLUMN approved_claim_id")
    op.execute("ALTER TABLE public.event_claims DROP CONSTRAINT ck_event_claims_status")
    op.execute("UPDATE public.event_claims SET status = 'rejected' WHERE status = 'revoked'")
    op.execute("UPDATE public.event_claims SET proof_path = '' WHERE proof_path IS NULL")
    op.execute(
        """
        ALTER TABLE public.event_claims
            ADD CONSTRAINT ck_event_claims_status
                CHECK (status IN ('pending', 'approved', 'rejected')),
            DROP CONSTRAINT ck_event_claims_pending_proof,
            DROP COLUMN reason_for_host,
            ALTER COLUMN proof_path SET NOT NULL
        """
    )
