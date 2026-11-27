"""Instant Cycle 3: the automated dispatch audit (migration 0025, append-only)."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class AttemptOutcome(StrEnum):
    OFFERED = "offered"
    NO_CANDIDATE = "no_candidate"
    SKIPPED = "skipped"
    FAILED = "failed"


class DispatchAttempt(Base):
    __tablename__ = "dispatch_attempts"
    __table_args__ = (
        CheckConstraint(in_values("outcome", [o.value for o in AttemptOutcome]), name="outcome_valid"),
        CheckConstraint("outcome != 'offered' OR (worker_id IS NOT NULL AND offer_id IS NOT NULL)",
                        name="offer_recorded"),
        Index("ix_dispatch_attempts_job_id_id", "job_id", "id"),
        Index("ix_dispatch_attempts_outcome_created_at", "outcome", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    offer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
