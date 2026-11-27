"""T2-M5: `sos_alerts` and `sos_notes` (migration 0037). NEW / RECONSTRUCTED.

One row per SOS raised by the customer (E-100) or the assigned partner (E-101) on an active job: open -> acknowledged
(by staff, within 2 minutes, else escalated to on-call by SMS) -> closed (with a reason). A burst above the rate limit
is still recorded (`rate_limited`). Location and the short note are the reporter's own; no phone number is stored."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, DateTime, Double, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class SosStatus(StrEnum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    CLOSED = "closed"


class Reporter(StrEnum):
    CUSTOMER = "customer"
    WORKER = "worker"


LIVE = (SosStatus.OPEN.value, SosStatus.ACKNOWLEDGED.value)


class SosAlert(Base):
    __tablename__ = "sos_alerts"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in SosStatus]), name="status_valid"),
        CheckConstraint(in_values("reporter_type", [r.value for r in Reporter]), name="reporter_type_valid"),
        CheckConstraint("status <> 'acknowledged' OR acknowledged_at IS NOT NULL", name="acknowledged_recorded"),
        CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name="closed_recorded"),
        Index("ix_sos_alerts_job_status", "job_id", "status"),
        Index("ix_sos_alerts_status_created", "status", "created_at"),
        Index("ix_sos_alerts_reporter", "reporter_type", "reporter_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    reporter_type: Mapped[str] = mapped_column(String(16), nullable=False)
    reporter_id: Mapped[str] = mapped_column(String(64), nullable=False)
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # the job's partner when raised
    latitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    rate_limited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    close_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # H5 (REVIEW_S1, migration 0043): when the SOS was still not closed 2 hours after it was raised, the ops head was
    # alerted (once).
    open_too_long_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ContactRevealGrant(Base):
    """H5 (REVIEW_S1, migration 0043): a contact reveal is a stored, time-limited grant per staff member, job and party,
    with the reason. `expires_at` = the earlier of the grant start + 2 hours and the close of the SOS it rests on
    (set to the close time when that SOS closes). Inside the window a repeat call is served from the SAME grant (never
    extended); after it, contact is refused until a new grant with a new reason. The phone number is never stored."""

    __tablename__ = "contact_reveal_grants"
    __table_args__ = (
        CheckConstraint(in_values("party", ["customer", "partner"]), name="party_valid"),
        CheckConstraint("expires_at >= granted_at", name="expires_after_start"),
        CheckConstraint("length(trim(reason_code)) > 0", name="reason_not_blank"),
        Index("ix_contact_reveal_grants_lookup", "actor", "job_id", "party", "expires_at"),
        Index("ix_contact_reveal_grants_sos", "sos_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    party: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(500), nullable=False)
    sos_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("sos_alerts.id", ondelete="RESTRICT"), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SosNote(Base):
    __tablename__ = "sos_notes"
    __table_args__ = (CheckConstraint("length(trim(body)) > 0", name="body_not_blank"),
                      Index("ix_sos_notes_sos", "sos_id", "id"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sos_id: Mapped[int] = mapped_column(Integer, ForeignKey("sos_alerts.id", ondelete="RESTRICT"), nullable=False)
    author: Mapped[str] = mapped_column(String(128), nullable=False)
    body: Mapped[str] = mapped_column(String(2000), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
