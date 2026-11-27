"""ANL-RM-001 (migration 0048): the Regular read model. One row per booking (the highest-seq snapshot) and one row per
accepted event (for timings). Uids, status, money in paise, profession, city and times only: no address, coordinates,
phone, name, free text, code or token. Never written back to Firestore; never mixed with Instant jobs."""

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class RegularRmBooking(Base):
    __tablename__ = "regular_rm_bookings"
    __table_args__ = (
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint("payment_status IN ('paid', 'unpaid')", name="payment_status_valid"),
        CheckConstraint("price_source IN ('server', 'legacy')", name="price_source_valid"),
        CheckConstraint("(amount_minor IS NULL OR amount_minor >= 0) AND (additional_work_minor IS NULL OR "
                        "additional_work_minor >= 0) AND (total_minor IS NULL OR total_minor >= 0)",
                        name="money_not_negative"),
        Index("ix_regular_rm_bookings_booked", "booked_at"),
    )

    booking_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    last_event_id: Mapped[str] = mapped_column(String(160), nullable=False)
    last_action: Mapped[str] = mapped_column(String(40), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    customer_uid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    partner_uid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    job_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    profession: Mapped[str | None] = mapped_column(String(100), nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    time_slot_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    price_source: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    additional_work_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    additional_work_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payment_status: Mapped[str] = mapped_column(String(16), nullable=False)
    payment_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    customer_payment_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cancelled_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cancellation_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    invoice_linked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    completed_with_otp: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RegularRmEvent(Base):
    """One accepted event (append-only): the timeline the KPIs use (accept, arrive, complete, cancel times)."""

    __tablename__ = "regular_rm_events"
    __table_args__ = (
        UniqueConstraint("booking_id", "seq", name="uq_regular_rm_events_booking_seq"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        Index("ix_regular_rm_events_action", "action", "occurred_at"),
    )

    event_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    booking_id: Mapped[str] = mapped_column(String(128), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
