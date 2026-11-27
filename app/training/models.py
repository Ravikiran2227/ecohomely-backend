"""Training assignments and assessment results (Module 28) — the backend
side of the Worker App's `WorkerTrainingAssignment` (Module 13).

The assignment reuses the qualification `TrainingStatus` lifecycle, as the
app does; no other states exist. An assessment row records one operations
PASS/FAIL decision; a retraining cycle adds another, so history is kept.
Neither table is a qualification: `worker_qualifications` (Module 27)
remains the only eligibility gate."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values
from app.eligibility.models import TrainingStatus


class AssessmentResult(StrEnum):
    PASS = "pass"
    FAIL = "fail"


class WorkerTrainingAssignment(TimestampMixin, Base):
    __tablename__ = "worker_training_assignments"
    __table_args__ = (
        UniqueConstraint("worker_id", "course_id", name="uq_worker_training_assignments_worker_id_course_id"),
        CheckConstraint(in_values("status", [v.value for v in TrainingStatus]), name="status_valid"),
        CheckConstraint("progress_percent >= 0 AND progress_percent <= 100", name="progress_in_range"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False)
    course_id: Mapped[str] = mapped_column(String(100), nullable=False)
    service_id: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    progress_percent: Mapped[int] = mapped_column(Integer, nullable=False)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    assessment_ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TrainingAssessment(TimestampMixin, Base):
    __tablename__ = "training_assessments"
    __table_args__ = (
        CheckConstraint(in_values("result", [v.value for v in AssessmentResult]), name="result_valid"),
        Index("ix_training_assessments_assignment_id", "assignment_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("worker_training_assignments.id", ondelete="CASCADE"), nullable=False)
    result: Mapped[str] = mapped_column(String(8), nullable=False)
    assessed_by: Mapped[str] = mapped_column(String(64), nullable=False)  # operations actor id
    assessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
