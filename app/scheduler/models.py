"""Instant Cycle 4: one heartbeat row per scheduler task (migration 0026)."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class TaskStatus(StrEnum):
    OK = "ok"
    PROBLEMS = "problems"
    ERROR = "error"
    SKIPPED_LOCKED = "skipped_locked"


class SchedulerHeartbeat(Base):
    __tablename__ = "scheduler_heartbeats"
    __table_args__ = (
        CheckConstraint("last_status IS NULL OR " + in_values("last_status", [s.value for s in TaskStatus]),
                        name="last_status_valid"),
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures_non_negative"),
    )

    task: Mapped[str] = mapped_column(String(32), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
