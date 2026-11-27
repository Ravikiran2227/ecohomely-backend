"""T-M3 (contract E-90, decision D4; migration 0039): two-way ratings. After a job is COMPLETED (quality passed) the customer
rates the partner and the partner rates the customer, once each, within the rating window (7 days, a setting). Stars 1 to 5,
tags from a configurable list, an optional comment. No rating has an automatic consequence."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

PARTIES = ("customer", "partner")  # who GAVE the rating


class JobRating(Base):
    __tablename__ = "job_ratings"
    __table_args__ = (
        UniqueConstraint("job_id", "party", name="uq_job_ratings_job_id_party"),
        CheckConstraint(in_values("party", list(PARTIES)), name="party_valid"),
        CheckConstraint("stars BETWEEN 1 AND 5", name="stars_valid"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    party: Mapped[str] = mapped_column(String(8), nullable=False)
    rater_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ratee_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stars: Mapped[int] = mapped_column(Integer, nullable=False)
    tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
