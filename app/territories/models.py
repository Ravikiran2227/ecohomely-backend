"""Service territories (Module 30): an explicit, operations-managed
dispatch constraint — which territories a worker serves, and which
territory a job belongs to (`Job.territory_id`).

Territory is NOT the worker's current GPS position (that stays an
arrival/execution concept, Module 6) and grants no service eligibility:
skills, qualifications, availability and capacity are evaluated
separately. No geometry, radius or distance — ids and assignments only.

Assignments are one row per worker+territory, deactivated rather than
deleted (like skills), so no job/offer/event history is affected."""

from sqlalchemy import Boolean, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class ServiceTerritory(TimestampMixin, Base):
    __tablename__ = "service_territories"
    __table_args__ = (UniqueConstraint("code", name="uq_service_territories_code"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)


class WorkerServiceTerritory(TimestampMixin, Base):
    __tablename__ = "worker_service_territories"
    __table_args__ = (
        UniqueConstraint("worker_id", "territory_id", name="uq_worker_service_territories_worker_id_territory_id"),
        # "Who covers this territory?"
        Index("ix_worker_service_territories_territory_id", "territory_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False)
    # RESTRICT: territories are deactivated, never deleted from under assignments.
    territory_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("service_territories.id", ondelete="RESTRICT"), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
