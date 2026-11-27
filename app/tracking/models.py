"""T-M2b (contract S7, BKD-TRK-001, BKD-SAF-001; migration 0038): live travel tracking, ONLY while the job is `en_route`.

- `job_location_points`: the partner's position points, accepted only while the job is `en_route` (E-61), unique per job and
  `recorded_at`;
- `job_share_links`: the customer's "share my trip" links (E-63). Only the SHA-256 of the unguessable token is stored; a link
  ends at arrival or cancellation (computed from the job status) or when the customer revokes it;
- `job_share_views`: every view of a link is logged (E-64)."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Double, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class JobLocationPoint(Base):
    __tablename__ = "job_location_points"
    __table_args__ = (
        UniqueConstraint("job_id", "recorded_at", name="uq_job_location_points_job_id_recorded_at"),
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_valid"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_valid"),
        CheckConstraint("accuracy_m IS NULL OR accuracy_m >= 0", name="accuracy_valid"),
        Index("ix_job_location_points_job_id_recorded_at", "job_id", "recorded_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    latitude: Mapped[float] = mapped_column(Double, nullable=False)
    longitude: Mapped[float] = mapped_column(Double, nullable=False)
    accuracy_m: Mapped[float | None] = mapped_column(Double, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class JobShareLink(Base):
    __tablename__ = "job_share_links"
    __table_args__ = (Index("ix_job_share_links_job_id", "job_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    customer_id: Mapped[str] = mapped_column(String(64), ForeignKey("customers.id", ondelete="RESTRICT"),
                                             nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class JobShareView(Base):
    __tablename__ = "job_share_views"
    __table_args__ = (
        CheckConstraint("outcome IN ('shown', 'ended', 'revoked')", name="outcome_valid"),
        Index("ix_job_share_views_link_id", "link_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    link_id: Mapped[str] = mapped_column(String(64), ForeignKey("job_share_links.id", ondelete="RESTRICT"),
                                         nullable=False)
    viewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(8), nullable=False)
