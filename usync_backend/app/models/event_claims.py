import uuid
from datetime import datetime
from typing import Literal, get_args

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# The API's schemas use these too, so the two can't drift apart.
ClaimStatus = Literal["pending", "approved", "rejected", "revoked"]
ClaimRole = Literal["owner", "organizer", "staff", "other"]
ContactMethod = Literal["email", "discord", "twitter"]


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class EventClaims(Base):
    """
    SQL Alchemy model describing the event_claims table: a host account asking to be recorded as
    the owner of an existing listing. uSync staff review it (claim_review). A revoked one was approved
    and then undone.
    """

    __tablename__ = "event_claims"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column()
    description: Mapped[str] = mapped_column()
    contact_method: Mapped[str] = mapped_column()
    contact: Mapped[str] = mapped_column()
    # Path in a private bucket (<account_id>/<claim_id>.webp), never a public URL. Null once the
    # picture is deleted.
    proof_path: Mapped[str | None] = mapped_column()
    status: Mapped[str] = mapped_column(default="pending", server_default=text("'pending'"))
    # Only uSync staff see it. What the host is told is in reason_for_host, so a note can't be sent to
    # them by mistake.
    review_note: Mapped[str | None] = mapped_column(nullable=True)
    # Why it was rejected, or its approval undone.
    reason_for_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )

    @hybrid_property
    def is_waiting(self) -> bool:
        """Whether uSync staff still have to review it, for queries too."""

        return self.status == "pending"

    __table_args__ = (
        CheckConstraint(_in("status", get_args(ClaimStatus)), name="ck_event_claims_status"),
        CheckConstraint(
            "status <> 'pending' OR proof_path IS NOT NULL", name="ck_event_claims_pending_proof"
        ),
        CheckConstraint(_in("role", get_args(ClaimRole)), name="ck_event_claims_role"),
        CheckConstraint(
            _in("contact_method", get_args(ContactMethod)), name="ck_event_claims_contact_method"
        ),
        # One open claim per account per event. Approved/rejected ones don't count, so a rejected
        # host can try again with better proof.
        Index(
            "uq_event_claims_pending",
            "event_id",
            "account_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )
