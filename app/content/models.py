"""Dynamic content (handover v1.32 10P item 4; NEW / RECONSTRUCTED, CR-T85, CR-T86; migration 0060).

A content item (banner, offer, announcement) is shown in ONE predefined app slot (`app.content.slots`), optionally only
for some pincodes and services, between `start_at` and `end_at`, ordered by `priority`. Life cycle: draft -> in_review
-> published | rejected; rejected -> draft (edited again); published -> deactivated (final). Publishing needs a second
person (never the author or the submitter; DB CHECK). Impressions and clicks are counted per item and day (no user, no
device, no IP). Rows are never deleted."""

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class ContentStatus(StrEnum):
    DRAFT = "draft"
    IN_REVIEW = "in_review"
    PUBLISHED = "published"
    REJECTED = "rejected"
    DEACTIVATED = "deactivated"


CONTENT_TYPES = ("banner", "offer", "announcement")


class ContentItem(Base):
    __tablename__ = "content_items"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in ContentStatus]), name="status_valid"),
        CheckConstraint(in_values("content_type", list(CONTENT_TYPES)), name="type_valid"),
        CheckConstraint("end_at > start_at", name="window_valid"),
        CheckConstraint("priority >= 0 AND priority <= 100", name="priority_valid"),
        CheckConstraint("reviewed_by IS NULL OR (reviewed_by <> created_by AND reviewed_by <> submitted_by)",
                        name="two_different_people"),
        CheckConstraint("status NOT IN ('published', 'deactivated') OR reviewed_by IS NOT NULL",
                        name="reviewed_before_publishing"),
        CheckConstraint("version >= 1", name="version_valid"),
        Index("ix_content_items_slot_status", "slot", "status", "start_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # ci-<hex>
    content_type: Mapped[str] = mapped_column(String(16), nullable=False)
    slot: Mapped[str] = mapped_column(String(48), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str | None] = mapped_column(String(500), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    link_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    pincodes: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)  # None = every pincode
    services: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)  # None = every service
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    submitted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deactivated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deactivate_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ContentCounter(Base):
    """Impressions and clicks of one item on one IST day. No user, device or address."""

    __tablename__ = "content_counters"
    __table_args__ = (CheckConstraint("impressions >= 0 AND clicks >= 0", name="counts_valid"),)

    item_id: Mapped[str] = mapped_column(String(40), ForeignKey(
        "content_items.id", ondelete="RESTRICT", name="fk_content_counters_item"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    impressions: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    clicks: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
