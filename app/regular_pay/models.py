"""Stage 3 FIN-PAY-006 (contract section 16.2; migration 0052): Regular online payment orders and their outbox.

05 owns the payment record (ADR-26); the Regular booking stays in Firestore and its lifecycle is unchanged (OD-R1-3).
The amount comes from the Functions callable, which reads the server-written booking amount; a customer never sends
one. A Functions writer pulls `regular_payment_events` and sets the booking's server-only paid fields. No contact data,
no address: uids, ids and money only. Rows are never deleted."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class RegularOrderStatus(StrEnum):
    CREATED = "created"
    CAPTURED = "captured"
    EXPIRED = "expired"
    FAILED = "failed"


EVENT_TYPES = ("regular.payment_captured",)


class RegularPaymentOrder(Base):
    __tablename__ = "regular_payment_orders"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in RegularOrderStatus]), name="status_valid"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("(status = 'captured') = (provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                        name="captured_has_payment"),
        Index("uq_regular_payment_orders_open", "booking_id", unique=True,
              postgresql_where=text("status = 'created'"), sqlite_where=text("status = 'created'")),
        Index("ix_regular_payment_orders_customer", "customer_uid", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    booking_id: Mapped[str] = mapped_column(String(128), nullable=False)
    customer_uid: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    capture_source: Mapped[str | None] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RegularPaymentEvent(Base):
    """The outbox the Functions pull (`GET /internal/regular/payment-events?after=`); `seq` is the cursor. One event per
    captured order (unique); only ever inserted."""

    __tablename__ = "regular_payment_events"
    __table_args__ = (CheckConstraint(in_values("event_type", list(EVENT_TYPES)), name="type_valid"),)

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    booking_id: Mapped[str] = mapped_column(String(128), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
