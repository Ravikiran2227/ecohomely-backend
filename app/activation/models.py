"""Instant Cycle 4: Ops-controlled worker activation audit (migration 0026)."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class StatusEventType(StrEnum):
    CREATED_INACTIVE = "created_inactive"
    ACTIVATED = "activated"
    DEACTIVATED = "deactivated"


class WorkerStatusEvent(Base):
    """Append-only (PostgreSQL trigger). A deactivation always has a reason."""

    __tablename__ = "worker_status_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [e.value for e in StatusEventType]), name="event_type_valid"),
        CheckConstraint("event_type != 'deactivated' OR reason IS NOT NULL", name="deactivation_has_reason"),
        Index("ix_worker_status_events_worker_id_id", "worker_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
