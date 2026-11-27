"""T2-M4: `earning_entries` (migration 0036), the worker earnings ledger (contract E-110). NEW / RECONSTRUCTED.

One credit per completed job (`kind = job_fee`, unique per job and kind), at the fixed fee of the versioned fee table
(`app/earnings/fee_table.py`; PROVISIONAL test values). Append-only: the database refuses UPDATE and DELETE (and
TRUNCATE on PostgreSQL); a correction would be a new entry of another kind (none exists in the MVP). `week` is the
ISO payout week in IST (`YYYY-Www`) the entry is paid with: the week of completion, or the next open week when that
week was already closed."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

ENTRY_KINDS = ("job_fee",)
FEE_STATUSES = ("provisional", "final")
MODELS = ("instant", "regular")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class EarningEntry(Base):
    __tablename__ = "earning_entries"
    __table_args__ = (
        UniqueConstraint("job_id", "kind", name="uq_earning_entries_job_kind"),
        CheckConstraint(_in("kind", ENTRY_KINDS), name="kind_valid"),
        CheckConstraint(_in("fee_status", FEE_STATUSES), name="fee_status_valid"),
        CheckConstraint(_in("model", MODELS), name="model_valid"),
        CheckConstraint("fee_minor > 0", name="fee_positive"),
        CheckConstraint("length(week) = 8", name="week_format"),
        Index("ix_earning_entries_worker_week", "worker_id", "week", "id"),
        Index("ix_earning_entries_week", "week", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    fee_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    fee_table_version: Mapped[str] = mapped_column(String(32), nullable=False)
    fee_status: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[str] = mapped_column(String(16), nullable=False)
    service_category: Mapped[str] = mapped_column(String(100), nullable=False)
    package_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    week: Mapped[str] = mapped_column(String(8), nullable=False)
    earned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
