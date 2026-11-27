from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values
from app.jobs.enums import JobPriority


class OfferStatus(StrEnum):
    """The Worker App's `JobOfferStatus`, one-to-one."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class JobOffer(TimestampMixin, Base):
    """A pointer record offering an existing job to one worker — mirrors the
    app's `WorkerJobOffer`. Carries no copy of the job's data."""

    __tablename__ = "job_offers"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in OfferStatus]), name="status_valid"),
        CheckConstraint(in_values("priority", [p.value for p in JobPriority]), name="priority_valid"),
        CheckConstraint("expires_at > offered_at", name="expiry_after_offer"),
        CheckConstraint(
            "status <> 'rejected' OR rejection_reason IS NOT NULL", name="rejection_has_reason"
        ),
        CheckConstraint(
            "status = 'pending' OR status = 'cancelled' OR response_at IS NOT NULL",
            name="response_recorded",
        ),
        Index("ix_job_offers_worker_id_offered_at", "worker_id", "offered_at"),
        Index("ix_job_offers_job_id", "job_id"),
        # At most one accepted offer per job: a second acceptance can never
        # be stored, even under a race.
        Index(
            "uq_job_offers_job_id_accepted",
            "job_id",
            unique=True,
            postgresql_where=text("status = 'accepted'"),
            sqlite_where=text("status = 'accepted'"),
        ),
        # Never two live offers of the same job to the same worker (Module 25).
        Index(
            "uq_job_offers_job_id_worker_id_pending",
            "job_id",
            "worker_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
        # Exactly one live offer per job at a time, whoever it is for
        # (Module 29: re-dispatch never overlaps the current offer).
        Index(
            "uq_job_offers_job_id_pending",
            "job_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    worker_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False
    )
    offered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    priority: Mapped[str] = mapped_column(String(16), nullable=False)
    response_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
