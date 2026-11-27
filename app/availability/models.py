"""Backend foundation (Module 25) for the Worker App's availability and
capacity models (`WorkerAvailability`, `WorkerCapacity`), reduced to what
dispatch reads. A worker's *current* status and *maximum* capacity are
stored; the active job count is never stored — it is derived from jobs and
offers (`app/availability/service.py`), so it cannot drift.

No write API exists yet (the app's availability screen is still mock-only);
rows come from the dev seed / operations."""

from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values


class AvailabilityStatus(StrEnum):
    """The app's `AvailabilityStatus`, one-to-one."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    ON_BREAK = "on_break"


class WorkerAvailability(TimestampMixin, Base):
    __tablename__ = "worker_availability"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in AvailabilityStatus]), name="status_valid"),
    )

    worker_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("workers.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorkerCapacity(TimestampMixin, Base):
    __tablename__ = "worker_capacity"
    __table_args__ = (CheckConstraint("max_capacity >= 1", name="max_capacity_positive"),)

    worker_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("workers.id", ondelete="CASCADE"), primary_key=True
    )
    max_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
