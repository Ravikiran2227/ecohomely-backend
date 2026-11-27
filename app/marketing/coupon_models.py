"""Coupons (contract 17.2, GRW-CPN-001, project-head changes C2/C3; migration 0061).

- `marketing_coupons`: proposed by MK with every amount (staff side only); `live` only after BOTH approvals - the
  offer by the head of D8 and the budget by FA - by two different people, neither the proposer (DB CHECKs).
  `spent_minor` is the sum of the discounts of reserved and redeemed redemptions (a cancelled one, unpaid or fully
  refunded, returns to the budget: C2, project-head decision 19 Nov 2026); it never exceeds the budget (CHECK, and a
  compare-and-set in the booking's transaction).
- `coupon_redemptions`: one per job (unique): reserved at booking, redeemed when the advance is captured (or the job
  completes without a payment), cancelled when the job is cancelled before payment or fully refunded (the budget is
  released in both cases). Until a general ledger exists this table is the record of the `coupon_discount` (C2).
- `coupon_attempts`: the customer's validation attempts for the rate limit; only a SHA-256 of the code is kept.
Rows are never deleted."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class CouponStatus(StrEnum):
    PROPOSED = "proposed"
    LIVE = "live"
    REJECTED = "rejected"
    STOPPED = "stopped"


REDEMPTION_STATUSES = ("reserved", "redeemed", "cancelled")


class MarketingCoupon(Base):
    __tablename__ = "marketing_coupons"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in CouponStatus]), name="status_valid"),
        CheckConstraint("discount_type IN ('percent', 'fixed')", name="type_valid"),
        CheckConstraint("value > 0 AND (discount_type <> 'percent' OR value <= 100)", name="value_valid"),
        CheckConstraint("valid_to > valid_from", name="window_valid"),
        CheckConstraint("per_person_limit >= 1", name="limit_valid"),
        CheckConstraint("total_budget_minor > 0 AND min_order_minor >= 0", name="amounts_valid"),
        CheckConstraint("spent_minor >= 0 AND spent_minor <= total_budget_minor", name="within_budget"),
        CheckConstraint("offer_decided_by IS NULL OR offer_decided_by <> proposed_by", name="offer_not_proposer"),
        CheckConstraint("budget_decided_by IS NULL OR budget_decided_by <> proposed_by", name="budget_not_proposer"),
        CheckConstraint("offer_decided_by IS NULL OR budget_decided_by IS NULL OR offer_decided_by <> budget_decided_by",
                        name="two_approvers"),
        CheckConstraint("status <> 'live' OR (offer_decided_by IS NOT NULL AND budget_decided_by IS NOT NULL)",
                        name="live_needs_both"),
        CheckConstraint("version >= 1", name="version_valid"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # cp-<hex>
    code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)  # upper case, A-Z0-9
    discount_type: Mapped[str] = mapped_column(String(8), nullable=False)
    value: Mapped[int] = mapped_column(BigInteger, nullable=False)  # whole percent, or paise for `fixed`
    eligible: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)  # {products?, services?, pincodes?}
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    per_person_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    total_budget_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    min_order_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    spent_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    campaign_id: Mapped[str | None] = mapped_column(String(40), ForeignKey(
        "marketing_campaigns.id", ondelete="RESTRICT", name="fk_marketing_coupons_campaign"), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    proposed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    offer_decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    offer_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    budget_decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    budget_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stopped_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CouponRedemption(Base):
    __tablename__ = "coupon_redemptions"
    __table_args__ = (
        CheckConstraint(in_values("status", list(REDEMPTION_STATUSES)), name="status_valid"),
        CheckConstraint("discount_minor > 0", name="discount_positive"),
        CheckConstraint("(status = 'cancelled') = (cancel_reason IS NOT NULL)", name="cancel_reason"),
        Index("ix_coupon_redemptions_coupon_customer", "coupon_id", "customer_id", "status"),
        Index("ix_coupon_redemptions_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    coupon_id: Mapped[str] = mapped_column(String(40), ForeignKey(
        "marketing_coupons.id", ondelete="RESTRICT", name="fk_coupon_redemptions_coupon"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "jobs.id", ondelete="RESTRICT", name="fk_coupon_redemptions_job"), nullable=False, unique=True)
    customer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    discount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    cancel_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CouponAttempt(Base):
    __tablename__ = "coupon_attempts"
    __table_args__ = (Index("ix_coupon_attempts_customer_created", "customer_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    code_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    valid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
