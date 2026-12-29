from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, SmallInteger, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AddressLookupSchedule(Base):
    """
    SQL Alchemy model describing the address_lookup_schedule table. Its only row is shared by every
    server, because Nominatim's limit of 1 request a second covers all of uSync. The row is created
    on first use, so whatever writes here has to handle it not existing yet.
    """

    __tablename__ = "address_lookup_schedule"

    id: Mapped[int] = mapped_column(
        SmallInteger, primary_key=True, autoincrement=False, default=1, server_default=text("1")
    )
    next_request_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    sweeper_next_try_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sweeper_failures: Mapped[int] = mapped_column(default=0, server_default=text("0"))

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_address_lookup_schedule_one_row"),
        CheckConstraint(
            "sweeper_failures >= 0", name="ck_address_lookup_schedule_sweeper_failures"
        ),
    )
