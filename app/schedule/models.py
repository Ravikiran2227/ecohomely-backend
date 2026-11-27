"""Worker work schedule (Module 34): when a worker is PLANNED to work.

Not availability (is the worker operationally available now?), capacity
(how much can they take?), eligibility (are they qualified?) or territory.
Nothing reads it to change those; dispatch (Module 36) only uses it as a
candidate filter at the job's service time (`scheduled_off`).

One row per worker + day + time block. Rows are deactivated, never
deleted, when operations replace the schedule; an identical block put back
reactivates its row. Times are local wall-clock times in the operating
timezone (`app/schedule/service.py`), minute precision, same day only
(start < end — no overnight blocks). Workforce type, territory, service,
availability and capacity are deliberately not stored here."""

from datetime import date, time
from enum import IntEnum, StrEnum

from sqlalchemy import (
    Boolean, CheckConstraint, Date, ForeignKey, Index, Integer, String, Text, Time, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values


class DayOfWeek(IntEnum):
    """Python's `date.weekday()`: 0 = Monday ... 6 = Sunday."""

    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


class WorkerScheduleEntry(TimestampMixin, Base):
    __tablename__ = "worker_schedule_entries"
    __table_args__ = (
        CheckConstraint("day_of_week >= 0 AND day_of_week <= 6", name="day_of_week_valid"),
        CheckConstraint("start_time < end_time", name="start_before_end"),
        # An identical block is one row (re-putting it reactivates that row).
        UniqueConstraint("worker_id", "day_of_week", "start_time", "end_time",
                         name="uq_worker_schedule_entries_block"),
        # "This worker's schedule (for a day)".
        Index("ix_worker_schedule_entries_worker_id_day_of_week", "worker_id", "day_of_week"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False)
    day_of_week: Mapped[int] = mapped_column(Integer, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ScheduleExceptionType(StrEnum):
    """Date-specific overrides of the weekly schedule (Module 35) — scheduling
    semantics only, not job statuses, attendance or leave approval."""

    DAY_OFF = "day_off"  # non-working that date, whatever the weekly schedule says
    WORKING_OVERRIDE = "working_override"  # that date's hours are its own blocks instead


class WorkerScheduleException(TimestampMixin, Base):
    """One date's exception for a worker (Module 35). `exception_date` is a
    calendar date in the operating timezone (`SCHEDULE_TIMEZONE`). At most
    one ACTIVE exception per worker + date; replacing or removing one
    deactivates its row (never deleted). A WORKING_OVERRIDE has one or more
    blocks; a DAY_OFF has none (checked by the service)."""

    __tablename__ = "worker_schedule_exceptions"
    __table_args__ = (
        CheckConstraint(in_values("exception_type", [t.value for t in ScheduleExceptionType]), name="type_valid"),
        # The one authoritative active exception per worker and date.
        Index("uq_worker_schedule_exceptions_worker_id_date_active", "worker_id", "exception_date", unique=True,
              postgresql_where=text("active"), sqlite_where=text("active")),
        Index("ix_worker_schedule_exceptions_worker_id_date", "worker_id", "exception_date"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False)
    exception_date: Mapped[date] = mapped_column(Date, nullable=False)
    exception_type: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)


class WorkerScheduleExceptionBlock(Base):
    """A WORKING_OVERRIDE's working window on its date (same day, start < end)."""

    __tablename__ = "worker_schedule_exception_blocks"
    __table_args__ = (
        CheckConstraint("start_time < end_time", name="start_before_end"),
        UniqueConstraint("exception_id", "start_time", "end_time", name="uq_worker_schedule_exception_blocks_block"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    exception_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("worker_schedule_exceptions.id", ondelete="CASCADE",
                               name="fk_worker_schedule_exception_blocks_exception"), nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
