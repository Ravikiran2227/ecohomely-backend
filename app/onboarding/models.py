"""Instant Cycle 3: worker applications and KYC review (migration 0025).

Never a full identity-document number: only its last four characters. No
document image is stored in Cycle 3 (storage + Aadhaar handling: Owner)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class ApplicationStatus(StrEnum):
    SUBMITTED = "submitted"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"


OPEN_APPLICATION = frozenset({ApplicationStatus.SUBMITTED, ApplicationStatus.UNDER_REVIEW})


class DocumentType(StrEnum):
    AADHAAR = "aadhaar"
    PAN = "pan"
    BANK = "bank"
    PHOTO = "photo"
    POLICE = "police"  # police verification certificate (0068)
    TOOL_KIT = "tool_kit"  # photo of the safety and tool kit (0068)


class DocumentStatus(StrEnum):
    SUBMITTED = "submitted"
    VERIFIED = "verified"
    REJECTED = "rejected"


class ApplicationEventType(StrEnum):
    SUBMITTED = "submitted"
    DOCUMENT_SUBMITTED = "document_submitted"
    REVIEW_STARTED = "review_started"
    DOCUMENT_VERIFIED = "document_verified"
    DOCUMENT_REJECTED = "document_rejected"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApplicationActorType(StrEnum):
    APPLICANT = "applicant"
    OPERATIONS = "operations"


class WorkerApplication(Base):
    __tablename__ = "worker_applications"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in ApplicationStatus]), name="status_valid"),
        CheckConstraint("status != 'rejected' OR decision_reason IS NOT NULL", name="rejection_has_reason"),
        CheckConstraint("(status = 'approved') = (worker_id IS NOT NULL)", name="approval_creates_worker"),
        Index("ix_worker_applications_status_created_at", "status", "created_at"),
        # One open application per sign-in.
        Index("uq_worker_applications_open_subject", "auth_subject", unique=True,
              postgresql_where=text("status IN ('submitted', 'under_review')"),
              sqlite_where=text("status IN ('submitted', 'under_review')")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    auth_subject: Mapped[str] = mapped_column(String(128), nullable=False)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    service_categories: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    preferred_area: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # T-M2 (E-03, handover 10F): what the partner states; Operations approve the final service pincodes at the decision.
    home_pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    requested_pincodes: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # S1-T3 (E-03, migration 0044): `solo` or `team` as the partner declared it; null = solo (earlier applications).
    partner_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # 0068: what the partner says about their experience; optional, shown to Operations.
    experience_years: Mapped[int | None] = mapped_column(Integer, nullable=True)
    about: Mapped[str | None] = mapped_column(String(200), nullable=True)
    approved_pincodes: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"),
                                                  nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerKycDocument(Base):
    __tablename__ = "worker_kyc_documents"
    __table_args__ = (
        CheckConstraint(in_values("doc_type", [d.value for d in DocumentType]), name="doc_type_valid"),
        CheckConstraint(in_values("status", [s.value for s in DocumentStatus]), name="status_valid"),
        CheckConstraint("number_last4 IS NULL OR length(number_last4) = 4", name="last4_only"),
        CheckConstraint("status != 'rejected' OR decision_reason IS NOT NULL", name="rejection_has_reason"),
        UniqueConstraint("application_id", "doc_type", name="uq_worker_kyc_documents_application_id_doc_type"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(String(64), ForeignKey("worker_applications.id", ondelete="RESTRICT"),
                                                nullable=False)
    doc_type: Mapped[str] = mapped_column(String(16), nullable=False)
    number_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    declaration: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # T-M2b (E-04): the verified KYC upload this document is bound to (null for a document without a file).
    upload_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerApplicationEvent(Base):
    """Append-only (DB triggers)."""

    __tablename__ = "worker_application_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [e.value for e in ApplicationEventType]), name="event_type_valid"),
        CheckConstraint(in_values("actor_type", [a.value for a in ApplicationActorType]), name="actor_type_valid"),
        Index("ix_worker_application_events_application_id_id", "application_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    application_id: Mapped[str] = mapped_column(String(64), ForeignKey("worker_applications.id", ondelete="RESTRICT"),
                                                nullable=False)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
