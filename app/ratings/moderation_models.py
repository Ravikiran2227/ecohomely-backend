"""Console list (CR-B5 / E-90c, migration 0049): review moderation. One row per moderated rating; no row = visible.
A hidden rating leaves the partner aggregate; every change is also in the staff audit trail."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ReviewModeration(Base):
    __tablename__ = "review_moderation"
    __table_args__ = (CheckConstraint("state IN ('visible', 'hidden')", name="state_valid"),)

    rating_id: Mapped[str] = mapped_column(String(64), ForeignKey("job_ratings.id", ondelete="RESTRICT"),
                                           primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
