"""Phase 2.6: a lease that keeps two runs of one maintenance command from overlapping."""

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MaintenanceLock(Base):
    """One row while a run of `name` holds the lease. Removed when the run
    ends; a crashed run's lease simply expires (`expires_at`)."""

    __tablename__ = "maintenance_locks"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder: Mapped[str] = mapped_column(String(64), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MaintenanceCursor(Base):
    """Phase 2.7.1: where a resumable maintenance pass stands (one row per
    command). `position` is the last item FULLY processed (null: start of a
    pass); a run only ever moves it past items it processed."""

    __tablename__ = "maintenance_cursors"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    position: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pass_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_pass_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
