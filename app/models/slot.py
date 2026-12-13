"""Local availability fixture; occupied slots are referenced by unique Ticket.slot."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Slot(Base):
    __tablename__ = "slots"
    slot_id: Mapped[str] = mapped_column(String, primary_key=True)
    service_code: Mapped[str] = mapped_column(String)
    master_id: Mapped[str] = mapped_column(String)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available: Mapped[bool] = mapped_column(Boolean)
