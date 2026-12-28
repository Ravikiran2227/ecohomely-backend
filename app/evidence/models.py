"""Phase 2.5B persistence (migration 0017_evidence_storage).

- `evidence_uploads`: one row per photo a worker uploads. Every field that
  makes evidence trustworthy (status, storage key, size, dimensions, hashes,
  verified_at) is written by the server only; the client's claims are kept
  as `declared_*` for diagnostics and never decide anything.
- `evidence_access_log`: append-only audit of upload outcomes and signed
  reads. Kept apart from `job_events`, so the job timeline, customer
  milestones and the event-type CHECK are unchanged.
- `evidence_legal_holds`: schema only. No API or deletion job exists yet;
  nothing in the backend deletes evidence.

Phase 2.5C (migration 0018_evidence_raw_lifecycle): the raw upload in the
holding area is tracked on the upload row (latest signed PUT expiry,
completion attempts, last transient failure, when the raw object was
deleted). See `app/evidence/lifecycle.py`.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values
from app.jobs.enums import EvidenceType


class UploadStatus(StrEnum):
    PENDING = "pending"        # intent issued; nothing confirmed
    VERIFIED = "verified"      # processed, hashed and stored under evidence/ by the server
    REJECTED = "rejected"      # failed validation (`rejected_reason`)
    EXPIRED = "expired"        # not completed before `expires_at`
    DELETING = "deleting"      # reserved for the retention workflow (not implemented)
    DELETED = "deleted"        # reserved for the retention workflow (not implemented)


class RejectionReason(StrEnum):
    EMPTY_FILE = "empty_file"
    FILE_TOO_LARGE = "file_too_large"
    UNSUPPORTED_FORMAT = "unsupported_format"
    CONTENT_TYPE_MISMATCH = "content_type_mismatch"
    CORRUPTED_IMAGE = "corrupted_image"
    ANIMATED_IMAGE = "animated_image"
    IMAGE_TOO_SMALL = "image_too_small"
    IMAGE_TOO_LARGE = "image_too_large"
    DUPLICATE_CONTENT = "duplicate_content"


class AuditAction(StrEnum):
    UPLOAD_INTENT_ISSUED = "upload_intent_issued"
    UPLOAD_VERIFIED = "upload_verified"
    UPLOAD_REJECTED = "upload_rejected"
    UPLOAD_EXPIRED = "upload_expired"
    SIGNED_READ_ISSUED = "signed_read_issued"
    COMPLETION_FAILED = "completion_failed"  # Phase 2.5C: transient failure, upload still pending
    INCOMING_DELETED = "incoming_deleted"    # Phase 2.5C: the raw holding-area object was removed
    SIGNED_READ_DENIED = "signed_read_denied"  # Phase 2.6: an authenticated principal was refused a read


class DenialReason(StrEnum):
    """Why a signed read was refused (`details.reason` of `signed_read_denied`)."""

    JOB_NOT_FOUND = "job_not_found"                  # 404; logged only (no job row to attach the audit to)
    NOT_ASSIGNED_WORKER = "not_assigned_worker"      # 403: another worker's job
    OUTSIDE_REVIEW_SCOPE = "outside_review_scope"    # 404: a reviewer asked for a job without a quality review
    EVIDENCE_NOT_FOUND = "evidence_not_found"        # 404: no such evidence on this job (another job's included)
    EVIDENCE_NOT_VIEWABLE = "evidence_not_viewable"  # 409: placeholder / not a verified stored photo


class AuditActorType(StrEnum):
    WORKER = "worker"
    CUSTOMER = "customer"  # own finished job, before/after only (owner, 2026-12-28)
    QUALITY_REVIEWER = "quality_reviewer"
    OPERATIONS = "operations"
    SYSTEM = "system"


ALLOWED_UPLOAD_CONTENT_TYPES = ("image/jpeg", "image/png")


class EvidenceUpload(TimestampMixin, Base):
    __tablename__ = "evidence_uploads"
    __table_args__ = (
        CheckConstraint(in_values("evidence_type", [t.value for t in EvidenceType]), name="type_valid"),
        CheckConstraint(in_values("status", [s.value for s in UploadStatus]), name="status_valid"),
        CheckConstraint(in_values("declared_content_type", list(ALLOWED_UPLOAD_CONTENT_TYPES)),
                        name="declared_content_type_valid"),
        CheckConstraint("declared_size_bytes > 0", name="declared_size_positive"),
        CheckConstraint(
            "status <> 'verified' OR (storage_key IS NOT NULL AND content_type IS NOT NULL "
            "AND size_bytes IS NOT NULL AND width_px IS NOT NULL AND height_px IS NOT NULL "
            "AND sha256 IS NOT NULL AND source_sha256 IS NOT NULL AND verified_at IS NOT NULL)",
            name="verified_complete"),
        CheckConstraint("(status = 'rejected') = (rejected_reason IS NOT NULL)", name="rejected_has_reason"),
        CheckConstraint("status NOT IN ('deleting', 'deleted') OR deleted_at IS NOT NULL",
                        name="deleted_has_time"),
        # Idempotency: one upload per client-generated id, per job and worker.
        Index("uq_evidence_uploads_client_upload_id", "job_id", "worker_id", "client_upload_id", unique=True),
        # Duplicate detection (U3): identical processed content at most once per job.
        Index("uq_evidence_uploads_job_id_sha256", "job_id", "sha256", unique=True,
              postgresql_where=text("status = 'verified'"), sqlite_where=text("status = 'verified'")),
        Index("ix_evidence_uploads_job_id_status", "job_id", "status"),
        Index("ix_evidence_uploads_job_id_source_sha256", "job_id", "source_sha256"),
        Index("ix_evidence_uploads_status_expires_at", "status", "expires_at"),
        CheckConstraint("completion_attempts >= 0", name="completion_attempts_non_negative"),
        Index("ix_evidence_uploads_status_incoming_deleted_at", "status", "incoming_deleted_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # RESTRICT: evidence never disappears with a job.
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"),
                                           nullable=False)
    evidence_type: Mapped[str] = mapped_column(String(16), nullable=False)
    client_upload_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    declared_content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    declared_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    incoming_key: Mapped[str] = mapped_column(String(300), nullable=False)
    storage_key: Mapped[str | None] = mapped_column(String(300), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    width_px: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height_px: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # SHA-256 (hex) of the stored JPEG and of the bytes the client uploaded.
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_format: Mapped[str | None] = mapped_column(String(8), nullable=True)
    rejected_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Phase 2.5C: raw upload lifecycle. The latest signed PUT's expiry (a
    # client can write the raw object until then), failed completion attempts
    # (bounded), the last transient failure code, and when the raw object was
    # deleted (NULL: it may still exist).
    upload_url_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completion_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_failure_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    incoming_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvidenceAccessLog(Base):
    """Append-only. `details` holds reason codes only — never URLs, keys of
    other jobs, credentials or image content."""

    __tablename__ = "evidence_access_log"
    __table_args__ = (
        CheckConstraint(in_values("action", [a.value for a in AuditAction]), name="action_valid"),
        CheckConstraint(in_values("actor_type", [a.value for a in AuditActorType]), name="actor_type_valid"),
        CheckConstraint("actor_type = 'system' OR actor_id IS NOT NULL", name="actor_identified"),
        Index("ix_evidence_access_log_job_id_created_at", "job_id", "created_at", "id"),
        Index("ix_evidence_access_log_upload_id", "upload_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    upload_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("evidence_uploads.id", ondelete="RESTRICT"), nullable=True)
    # The job_evidence id a signed read was issued for (no FK: audit outlives rows).
    evidence_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class EvidenceLegalHold(TimestampMixin, Base):
    """Schema only (Phase 2.5B). A hold covers one job or every job of one
    customer; while unreleased it will block any future deletion. Staff ids
    are recorded like `quality_reviews.reviewer_id` (no FK)."""

    __tablename__ = "evidence_legal_holds"
    __table_args__ = (
        CheckConstraint("(job_id IS NULL) <> (customer_id IS NULL)", name="one_scope"),
        CheckConstraint("(released_at IS NULL) = (released_by_staff_id IS NULL)", name="release_recorded"),
        CheckConstraint("released_at IS NULL OR release_reason IS NOT NULL", name="release_has_reason"),
        Index("ix_evidence_legal_holds_job_id", "job_id"),
        Index("ix_evidence_legal_holds_customer_id", "customer_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"),
                                               nullable=True)
    customer_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("customers.id", ondelete="RESTRICT"),
                                                    nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    placed_by_staff_id: Mapped[str] = mapped_column(String(64), nullable=False)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    released_by_staff_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    release_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
