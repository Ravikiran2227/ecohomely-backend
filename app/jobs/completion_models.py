"""Persistence for the completion flow (Module 23): the submitted checklist,
evidence references, the customer's confirmation and the quality review /
issue. Each mirrors the Worker App model of the same name."""

from datetime import datetime

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text,
)
from sqlalchemy.orm import Mapped, mapped_column

import app.evidence.models  # noqa: F401  - `evidence_uploads`, referenced by JobEvidence
from app.db.base import Base, TimestampMixin, in_values
from app.jobs.enums import (
    CustomerConfirmationStatus, EvidenceType, QualityIssueStatus, QualityIssueType,
    QualityReviewStatus,
)


class JobChecklistItem(TimestampMixin, Base):
    """One item of a job's submitted checklist (app `ChecklistItem`). Title
    and required flag are copied from the server catalog at submission, so
    the record keeps what the worker was actually asked to do."""

    __tablename__ = "job_checklist_items"
    __table_args__ = (
        CheckConstraint("NOT is_completed OR completed_at IS NOT NULL", name="completed_has_time"),
    )

    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True
    )
    item_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_completed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class JobEvidence(TimestampMixin, Base):
    """One piece of submitted evidence (app `JobEvidence`).

    Phase 2.5B: either a legacy client `reference` (e.g. a `mock://`
    placeholder; never verifiable) or a link to a server-verified upload
    (`evidence_upload_id`), whose `reference` is then exactly
    `evidence:<upload id>` — enforced by a CHECK."""

    __tablename__ = "job_evidence"
    __table_args__ = (
        CheckConstraint(in_values("evidence_type", [t.value for t in EvidenceType]), name="type_valid"),
        CheckConstraint("evidence_upload_id IS NULL OR reference = 'evidence:' || evidence_upload_id",
                        name="upload_reference"),
        Index("ix_job_evidence_job_id", "job_id"),
        # An upload backs at most one evidence item, ever.
        Index("uq_job_evidence_evidence_upload_id", "evidence_upload_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    worker_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False
    )
    evidence_type: Mapped[str] = mapped_column(String(16), nullable=False)
    reference: Mapped[str] = mapped_column(String(500), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Phase 2.5B: the verified upload this item was submitted from (NULL for legacy references).
    evidence_upload_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("evidence_uploads.id", ondelete="RESTRICT"), nullable=True
    )


class CustomerConfirmation(TimestampMixin, Base):
    """The customer's confirmation request/decision for a job (app
    `CustomerConfirmation`). One per job; `note` holds a decline reason."""

    __tablename__ = "customer_confirmations"
    __table_args__ = (
        CheckConstraint(
            in_values("status", [s.value for s in CustomerConfirmationStatus]), name="status_valid"
        ),
        CheckConstraint("status <> 'declined' OR note IS NOT NULL", name="decline_has_reason"),
        CheckConstraint("status = 'pending' OR decided_at IS NOT NULL", name="decision_recorded"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class QualityIssue(TimestampMixin, Base):
    """A quality problem raised against a job (app `QualityIssue`).
    `created_at` is the issue's creation time. Resolution is out of scope."""

    __tablename__ = "quality_issues"
    __table_args__ = (
        CheckConstraint(in_values("issue_type", [t.value for t in QualityIssueType]), name="type_valid"),
        CheckConstraint(in_values("status", [s.value for s in QualityIssueStatus]), name="status_valid"),
        Index("ix_quality_issues_job_id", "job_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    issue_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class QualityReview(TimestampMixin, Base):
    """The quality review of a job (app `QualityReview`). One per job;
    `created_at` is when review started. A failed review always carries a
    reason and links the issue it raised. `reviewer_id` identifies the
    reviewer principal, never a worker."""

    __tablename__ = "quality_reviews"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in QualityReviewStatus]), name="status_valid"),
        CheckConstraint(
            "status <> 'failed' OR (note IS NOT NULL AND issue_id IS NOT NULL)",
            name="failure_has_reason_and_issue",
        ),
        CheckConstraint("status = 'pending' OR reviewed_at IS NOT NULL", name="decision_recorded"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reviewer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    issue_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("quality_issues.id", ondelete="RESTRICT"), nullable=True
    )
