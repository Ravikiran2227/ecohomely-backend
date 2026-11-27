"""S1-T4 (PROPOSED contract R1 section 4; CUS-TOL-001, FIN-TOL-001): ToLet payment orders, the listing state 05 owns
(paid-until and moderation), the moderation queue and the outbox Cloud Functions read. Migration 0045.

Listings, enquiries and chat stay in Firestore; 05 never reads Firestore. 05 is the ONLY writer of payment and moderation
state; a Function applies the outbox events to the listing (server-only fields). No phone, no street address, no free
text from the owner beyond the listing title and area label. Rows are never deleted."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class ToletOrderStatus(StrEnum):
    CREATED = "created"
    CAPTURED = "captured"
    EXPIRED = "expired"
    FAILED = "failed"


class ModerationState(StrEnum):
    VISIBLE = "visible"
    HIDDEN = "hidden"


class ReviewStatus(StrEnum):
    OPEN = "open"
    REVIEWED = "reviewed"


PLAN_CODES = ("weekly", "monthly")
EVENT_TYPES = ("tolet.payment_captured", "tolet.expired", "tolet.moderation_changed")


class ToletOrder(Base):
    __tablename__ = "tolet_orders"
    __table_args__ = (
        CheckConstraint(in_values("plan_code", list(PLAN_CODES)), name="plan_valid"),
        CheckConstraint(in_values("status", [s.value for s in ToletOrderStatus]), name="status_valid"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("(status = 'captured') = (provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                        name="captured_has_payment"),
        Index("ix_tolet_orders_listing_owner", "listing_id", "owner_uid"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    listing_id: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    plan_code: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ToletListingState(Base):
    """What 05 decides about a listing: paid until when, and whether moderation hid it."""

    __tablename__ = "tolet_listing_states"
    __table_args__ = (
        CheckConstraint(in_values("moderation_state", [s.value for s in ModerationState]), name="moderation_valid"),
    )

    listing_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expiry_sent_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    moderation_state: Mapped[str] = mapped_column(String(8), nullable=False, default=ModerationState.VISIBLE.value)
    moderation_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    moderated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    moderated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ToletReviewItem(Base):
    __tablename__ = "tolet_review_items"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in ReviewStatus]), name="status_valid"),
        CheckConstraint(in_values("event", ["created", "edited"]), name="event_valid"),
        CheckConstraint("photo_count >= 0", name="photo_count_valid"),
        Index("ix_tolet_review_items_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    listing_id: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    area_label: Mapped[str] = mapped_column(String(80), nullable=False)
    pincode: Mapped[str | None] = mapped_column(String(6), nullable=True)
    photo_count: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    event: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision: Mapped[str | None] = mapped_column(String(8), nullable=True)


class ToletEvent(Base):
    """The outbox: Cloud Functions pull it (`GET /internal/tolet/events?after=`) and apply each event to the listing.
    `seq` is the cursor; events are only ever inserted."""

    __tablename__ = "tolet_events"
    __table_args__ = (CheckConstraint(in_values("event_type", list(EVENT_TYPES)), name="type_valid"),)

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    listing_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)  # JSON, no contact data
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
