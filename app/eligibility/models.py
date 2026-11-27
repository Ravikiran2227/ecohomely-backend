"""Backend foundation (Module 25) for the Worker App's skill and
training/qualification records (`WorkerSkill`, `WorkerQualification`).
Eligibility itself is never stored — it is derived from these
(`app/eligibility/service.py`), exactly as the app derives it.

`service_id` is the app's `ServiceReference.id`: the service category name
trimmed and lower-cased (e.g. "ac servicing"). Workers only read these
(Module 27); rows are written by the dev seed and the dev-only operations
routes (the training authority) — never by the worker."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values


class SkillLevel(StrEnum):
    BASIC = "basic"
    INTERMEDIATE = "intermediate"
    ADVANCED = "advanced"


class SkillStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class TrainingStatus(StrEnum):
    """The app's `TrainingStatus`, one-to-one."""

    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    ASSESSMENT_REQUIRED = "assessment_required"
    APPROVED = "approved"
    RETRAINING_REQUIRED = "retraining_required"


class WorkerSkill(TimestampMixin, Base):
    __tablename__ = "worker_skills"
    __table_args__ = (
        UniqueConstraint("worker_id", "service_id", name="uq_worker_skills_worker_id_service_id"),
        CheckConstraint(in_values("level", [v.value for v in SkillLevel]), name="level_valid"),
        CheckConstraint(in_values("status", [v.value for v in SkillStatus]), name="status_valid"),
        # "Who can do this service?"
        Index("ix_worker_skills_service_id", "service_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False)
    service_id: Mapped[str] = mapped_column(String(100), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)


class WorkerQualification(TimestampMixin, Base):
    __tablename__ = "worker_qualifications"
    __table_args__ = (
        UniqueConstraint("worker_id", "service_id", name="uq_worker_qualifications_worker_id_service_id"),
        CheckConstraint(in_values("status", [v.value for v in TrainingStatus]), name="status_valid"),
        CheckConstraint("status <> 'approved' OR approved_at IS NOT NULL", name="approval_recorded"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False)
    service_id: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
