"""S1-T3 (PROPOSED contract R1 section 3; FIN-SUB-001): a partner's subscription payment order. Migration 0044.

Its own table, not `payments` (a job payment is unique per job; a subscription has no job). The amount is the server's
configured plan price at order time (never the client's). One capture per order: `provider_payment_id` is unique and the
`created -> captured` change is a compare-and-set. Rows are never deleted."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class OrderStatus(StrEnum):
    CREATED = "created"
    CAPTURED = "captured"
    EXPIRED = "expired"
    FAILED = "failed"


class SubscriptionOrder(Base):
    __tablename__ = "subscription_orders"
    __table_args__ = (
        CheckConstraint(in_values("plan", ["solo", "team"]), name="plan_valid"),
        CheckConstraint(in_values("status", [s.value for s in OrderStatus]), name="status_valid"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("(status = 'captured') = (provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                        name="captured_has_payment"),
        Index("ix_subscription_orders_subject_status", "auth_subject", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    auth_subject: Mapped[str] = mapped_column(String(128), nullable=False)
    team_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plan: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
