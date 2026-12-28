"""Messages between the customer and the partner of one job."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class JobMessage(Base):
    __tablename__ = "job_messages"
    __table_args__ = (
        CheckConstraint("sender IN ('customer', 'partner')", name="sender_valid"),
        Index("ix_job_messages_job_id", "job_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    # The partner of the conversation: a later partner never sees an earlier partner's messages.
    worker_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sender: Mapped[str] = mapped_column(String(8), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
