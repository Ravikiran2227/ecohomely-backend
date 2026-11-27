"""T2-M1: consent ledger rows (migration 0030_t2_consent_ledger).

One row per consent decision (opt in or opt out), never edited: the current consent for a (subject, channel,
purpose) is the newest row. `source` says where the decision came from: the customer app (E-131), the waitlist
(E-31, copied by `app.consent.waitlist`), staff on behalf of the subject, or the 0030 backfill of existing
waitlist rows. Channel and purpose are stored as given (lower case); the API accepts only the known lists below."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, DateTime, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class SubjectType(StrEnum):
    CUSTOMER = "customer"
    WORKER = "worker"


class ConsentChannel(StrEnum):
    PUSH = "push"
    SMS = "sms"
    WHATSAPP = "whatsapp"
    EMAIL = "email"


class ConsentPurpose(StrEnum):
    # Waitlist: tell me when my pincode is served (the Customer app sends `service_availability`, E-31).
    SERVICE_AVAILABILITY = "service_availability"
    MARKETING = "marketing"
    # Rating reminders and feedback requests after a job.
    SERVICE_FEEDBACK = "service_feedback"
    # SMS to the customer's emergency contact during an SOS (E-102 opt-in; the subject is the customer).
    EMERGENCY_CONTACT = "emergency_contact"


class ConsentSource(StrEnum):
    APP = "app"
    WAITLIST = "waitlist"
    STAFF = "staff"
    BACKFILL = "backfill"


class ConsentRecord(Base):
    __tablename__ = "consent_records"
    __table_args__ = (
        CheckConstraint(in_values("subject_type", [s.value for s in SubjectType]), name="subject_type_valid"),
        CheckConstraint(in_values("source", [s.value for s in ConsentSource]), name="source_valid"),
        Index("ix_consent_records_subject_channel_purpose", "subject_type", "subject_id", "channel", "purpose", "id"),
    )

    # Insertion order: the newest row (highest id) for a (subject, channel, purpose) is the current consent.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_type: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False)
    text_version: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    # e.g. `waitlist:<id>`; never personal data.
    source_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Who recorded it: the subject itself (`customer:<id>`), a staff id, or `system`.
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ErasureState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"  # the subject's consent rows were deleted in the same transaction
    REJECTED = "rejected"


class ConsentErasureRequest(Base):
    """G4 (handover 10I, migration 0041): the ONLY way a `consent_records` row is deleted. A Compliance officer (CM)
    asks to erase one subject's consent rows; a DIFFERENT CM or SA approves, and the approval deletes them in the same
    transaction (the PostgreSQL trigger admits a DELETE only for the subject of an approved request named by the
    transaction). Audited: `consent.erasure_requested`, `consent.erasure_decided`, `consent.erased` (counts only)."""

    __tablename__ = "consent_erasure_requests"
    __table_args__ = (
        CheckConstraint(in_values("subject_type", [s.value for s in SubjectType]), name="subject_type_valid"),
        CheckConstraint(in_values("state", [s.value for s in ErasureState]), name="state_valid"),
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="two_different_people"),
        CheckConstraint("(state = 'pending') = (decided_at IS NULL)", name="decision_recorded"),
        CheckConstraint("length(trim(reason_code)) > 0", name="reason_not_blank"),
        Index("uq_consent_erasure_requests_pending", "subject_type", "subject_id", unique=True,
              postgresql_where=text("state = 'pending'"), sqlite_where=text("state = 'pending'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_type: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(100), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    erased_count: Mapped[int | None] = mapped_column(Integer, nullable=True)