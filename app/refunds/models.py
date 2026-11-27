"""T-M3 (contract E-95/E-96; migration 0039): a refund REQUEST. One person asks, a DIFFERENT person decides (two-person rule,
database CHECK `decided_by <> requested_by`); nothing is paid until the second person approves, and only then does the server
call the provider (E-96). A rejected request pays nothing."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class RequestState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class RefundRequest(Base):
    __tablename__ = "refund_requests"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(in_values("state", [s.value for s in RequestState]), name="state_valid"),
        CheckConstraint(in_values("reason", ["cancellation", "late_capture", "service_issue", "duplicate_payment",
                                             "goodwill", "other"]), name="reason_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="two_people"),
        CheckConstraint("(state = 'pending') = (decided_by IS NULL)", name="decision_recorded"),
        Index("ix_refund_requests_payment_id", "payment_id"),
        Index("ix_refund_requests_state_requested_at", "state", "requested_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payment_id: Mapped[str] = mapped_column(String(64), ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(24), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str] = mapped_column(String(8), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_role: Mapped[str] = mapped_column(String(8), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    refund_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
