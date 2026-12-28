"""Tips, partner bank accounts and withdrawal requests (owner, 2026-12-28)."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class JobTip(Base):
    """A customer's tip for the partner of a completed job. Paid to ECOHOMELY; the partner gets all of it."""

    __tablename__ = "job_tips"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("status IN ('created', 'captured')", name="status_valid"),
        Index("ix_job_tips_worker_id", "worker_id"),
        Index("uq_job_tips_captured_job", "job_id", unique=True, sqlite_where=text("status = 'captured'"),
              postgresql_where=text("status = 'captured'")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_order_id: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BankAccount(Base):
    """One bank account per partner. The account number is stored encrypted."""

    __tablename__ = "partner_bank_accounts"

    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"),
                                           primary_key=True)
    holder_name: Mapped[str] = mapped_column(String(100), nullable=False)
    ifsc: Mapped[str] = mapped_column(String(11), nullable=False)
    account_encrypted: Mapped[str] = mapped_column(String(255), nullable=False)
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Withdrawal(Base):
    """requested -> approved -> paid, or rejected. The bank details are copied at request time."""

    __tablename__ = "partner_withdrawals"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("status IN ('requested', 'approved', 'paid', 'rejected')", name="status_valid"),
        Index("ix_partner_withdrawals_worker_id", "worker_id"),
        Index("uq_partner_withdrawals_open", "worker_id", unique=True,
              sqlite_where=text("status IN ('requested', 'approved')"),
              postgresql_where=text("status IN ('requested', 'approved')")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    holder_name: Mapped[str] = mapped_column(String(100), nullable=False)
    ifsc: Mapped[str] = mapped_column(String(11), nullable=False)
    account_encrypted: Mapped[str] = mapped_column(String(255), nullable=False)
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    bank_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
