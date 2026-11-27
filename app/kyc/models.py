"""T-M2b (E-04, handover 10H): the KYC upload record. The file itself lives in the KYC storage port
(`app.kyc.storage`), never in the database; this row holds only metadata and the retention date.

Lifecycle: `pending` (intent created) -> `verified` (content received and validated: size, type by magic bytes, hash) or
`rejected`; `deleted` after retention (the object is removed, the row stays as the audit record)."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class KycUploadStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"
    DELETED = "deleted"


class KycUpload(Base):
    __tablename__ = "kyc_uploads"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in KycUploadStatus]), name="status_valid"),
        CheckConstraint("declared_size_bytes > 0", name="declared_size_positive"),
        CheckConstraint("status != 'verified' OR (sha256 IS NOT NULL AND size_bytes IS NOT NULL "
                        "AND retain_until IS NOT NULL)", name="verified_has_proof"),
        Index("ix_kyc_uploads_application_id", "application_id"),
        Index("ix_kyc_uploads_retain_until", "retain_until"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("worker_applications.id", ondelete="RESTRICT"), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    declared_content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    declared_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    storage_key: Mapped[str] = mapped_column(String(300), nullable=False)
    encrypted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rejected_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # a pending upload lapses
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
