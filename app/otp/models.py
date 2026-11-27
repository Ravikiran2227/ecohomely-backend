"""Instant Cycle 3: start / completion OTPs (migration 0025).

A code is never stored: only HMAC-SHA256(pepper, "job_id|purpose|code").
Rows are kept after use (superseded / locked / verified) as the audit of who
issued and who verified what, and to count issues per purpose."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values
from app.jobs.enums import JobStatus


class OtpPurpose(StrEnum):
    START = "start"
    COMPLETION = "completion"


class OtpStatus(StrEnum):
    ACTIVE = "active"
    VERIFIED = "verified"
    SUPERSEDED = "superseded"
    LOCKED = "locked"


# When the customer may issue a code, and when the worker may verify it.
ISSUABLE: dict[OtpPurpose, frozenset[JobStatus]] = {
    OtpPurpose.START: frozenset({JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED}),
    OtpPurpose.COMPLETION: frozenset({JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED}),
}
VERIFIABLE: dict[OtpPurpose, frozenset[JobStatus]] = {
    OtpPurpose.START: frozenset({JobStatus.ARRIVED}),
    OtpPurpose.COMPLETION: frozenset({JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED}),
}


class JobOtp(Base):
    __tablename__ = "job_otps"
    __table_args__ = (
        CheckConstraint(in_values("purpose", [p.value for p in OtpPurpose]), name="purpose_valid"),
        CheckConstraint(in_values("status", [s.value for s in OtpStatus]), name="status_valid"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("(status = 'verified') = (verified_at IS NOT NULL)", name="verification_recorded"),
        CheckConstraint("status != 'verified' OR verified_by_worker_id IS NOT NULL", name="verifier_identified"),
        Index("ix_job_otps_job_id_purpose_created_at", "job_id", "purpose", "created_at"),
        # One live code per job and purpose.
        Index("uq_job_otps_active", "job_id", "purpose", unique=True,
              postgresql_where=text("status = 'active'"), sqlite_where=text("status = 'active'")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    issued_by_customer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_by_worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
