"""Stage 3 AMC (contract 16.1; migration 0053). A subscription is a schedule, never a payment: pay per visit (C7), no
stored mandate, nothing prepaid. Each visit becomes a normal scheduled Instant job (`customer_subscription_visits`
records which job, or why the visit was skipped). Rows are never deleted; a cancelled subscription stays."""

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class SubscriptionStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"


PERIODS = ("monthly", "quarterly")
WINDOWS = ("morning", "afternoon", "evening")
CANCEL_REASONS = ("no_longer_needed", "moving", "price", "quality", "schedule", "other")
VISIT_OUTCOMES = ("created", "skipped")


class CustomerSubscription(Base):
    __tablename__ = "customer_subscriptions"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in SubscriptionStatus]), name="status_valid"),
        CheckConstraint(in_values("period", list(PERIODS)), name="period_valid"),
        CheckConstraint(in_values("preferred_window", list(WINDOWS)), name="window_valid"),
        CheckConstraint("preferred_weekday BETWEEN 0 AND 6", name="weekday_valid"),
        CheckConstraint("visits_per_period BETWEEN 1 AND 4 AND quantity >= 1", name="counts_valid"),
        CheckConstraint("visits_done >= 0", name="visits_done_valid"),
        CheckConstraint("(status = 'paused') = (paused_until IS NOT NULL)", name="paused_has_until"),
        CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)",
                        name="cancelled_has_reason"),
        CheckConstraint("cancel_reason IS NULL OR " + in_values("cancel_reason", list(CANCEL_REASONS)),
                        name="cancel_reason_valid"),
        # 409 `subscription_exists`: one live subscription per customer, plan and address.
        Index("uq_customer_subscriptions_live", "customer_id", "plan_code", "address_key", unique=True,
              postgresql_where=text("status <> 'cancelled'"), sqlite_where=text("status <> 'cancelled'")),
        Index("ix_customer_subscriptions_due", "status", "next_visit_at"),
        Index("ix_customer_subscriptions_customer", "customer_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(64), ForeignKey("customers.id", ondelete="RESTRICT"),
                                             nullable=False)
    plan_code: Mapped[str] = mapped_column(String(64), nullable=False)
    service_id: Mapped[str] = mapped_column(String(100), nullable=False)
    package_id: Mapped[str] = mapped_column(String(100), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    visits_per_period: Mapped[int] = mapped_column(Integer, nullable=False)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    interval_days: Mapped[int] = mapped_column(Integer, nullable=False)
    address: Mapped[str] = mapped_column(String(300), nullable=False)
    area: Mapped[str] = mapped_column(String(100), nullable=False)
    instructions: Mapped[str] = mapped_column(String(1000), nullable=False)
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    pincode: Mapped[str] = mapped_column(String(6), nullable=False)
    address_key: Mapped[str] = mapped_column(String(64), nullable=False)  # pincode + rounded pin: "same address"
    preferred_weekday: Mapped[int] = mapped_column(Integer, nullable=False)  # 0 = Monday (IST)
    preferred_window: Mapped[str] = mapped_column(String(16), nullable=False)
    first_visit_on: Mapped[date] = mapped_column(Date, nullable=False)  # IST date of visit 1
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    paused_until: Mapped[date | None] = mapped_column(Date, nullable=True)  # IST date; visits before it are skipped
    visits_done: Mapped[int] = mapped_column(Integer, nullable=False)  # visit numbers already created or skipped
    next_visit_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cancel_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)  # compare-and-set
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CustomerSubscriptionVisit(Base):
    """One row per visit number of a subscription: `created` (its job) or `skipped` (why). Only ever inserted."""

    __tablename__ = "customer_subscription_visits"
    __table_args__ = (
        UniqueConstraint("subscription_id", "visit_number", name="uq_customer_subscription_visits_number"),
        CheckConstraint(in_values("outcome", list(VISIT_OUTCOMES)), name="outcome_valid"),
        CheckConstraint("(outcome = 'created') = (job_id IS NOT NULL)", name="created_has_job"),
        CheckConstraint("(outcome = 'skipped') = (skip_reason IS NOT NULL)", name="skipped_has_reason"),
        CheckConstraint("visit_number >= 1", name="number_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subscription_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("customer_subscriptions.id", ondelete="RESTRICT",
                               name="fk_customer_subscription_visits_subscription"), nullable=False)
    visit_number: Mapped[int] = mapped_column(Integer, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(8), nullable=False)
    job_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="RESTRICT", name="fk_customer_subscription_visits_job"),
        nullable=True, unique=True)
    skip_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
