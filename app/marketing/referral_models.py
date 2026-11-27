"""Customer referrals (contract 17.3, GRW-REF-001; migration 0062). Customers only (partner referrals stay HOLD).

- `customer_referral_codes`: one shareable code per customer, created on the first E-365 read.
- `customer_referrals`: one row per referred customer (unique), written at sign-up when a new account names a known
  code. pending -> held (the referred customer's first paid job completed; `available_from` = completion + hold days)
  -> granted (reward coupons created) | refused (reason). Refusals recorded at sign-up: `self_referral`,
  `recycled_number`; at the grant: `refunded`, `limit_reached`, `referrer_inactive`. `same_device` and
  `same_payment_method` cannot be checked yet (05 holds no device id or payment-method fingerprint: OPEN).
  Only a SHA-256 of the referred phone is kept. Rows are never deleted."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values

REFERRAL_STATUSES = ("pending", "held", "granted", "refused")
REFUSE_REASONS = ("self_referral", "recycled_number", "same_device", "same_payment_method", "refunded",
                  "limit_reached", "referrer_inactive")


class CustomerReferralCode(Base):
    __tablename__ = "customer_referral_codes"

    customer_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "customers.id", ondelete="RESTRICT", name="fk_customer_referral_codes_customer"), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CustomerReferral(Base):
    __tablename__ = "customer_referrals"
    __table_args__ = (
        CheckConstraint(in_values("status", list(REFERRAL_STATUSES)), name="status_valid"),
        CheckConstraint("refuse_reason IS NULL OR " + in_values("refuse_reason", list(REFUSE_REASONS)),
                        name="reason_valid"),
        CheckConstraint("(status = 'refused') = (refuse_reason IS NOT NULL)", name="refused_has_reason"),
        CheckConstraint("referrer_id <> referred_id OR status = 'refused'", name="not_self"),
        CheckConstraint("status NOT IN ('held', 'granted') OR (job_id IS NOT NULL AND available_from IS NOT NULL)",
                        name="held_has_job"),
        CheckConstraint("(status = 'granted') = (referrer_coupon_id IS NOT NULL)", name="granted_has_reward"),
        Index("ix_customer_referrals_referrer", "referrer_id", "status"),
        Index("ix_customer_referrals_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    referrer_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "customers.id", ondelete="RESTRICT", name="fk_customer_referrals_referrer"), nullable=False)
    referred_id: Mapped[str] = mapped_column(String(64), ForeignKey(
        "customers.id", ondelete="RESTRICT", name="fk_customer_referrals_referred"), nullable=False, unique=True)
    referred_phone_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    refuse_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(64), ForeignKey(
        "jobs.id", ondelete="RESTRICT", name="fk_customer_referrals_job"), nullable=True)
    available_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    referrer_coupon_id: Mapped[str | None] = mapped_column(String(40), ForeignKey(
        "marketing_coupons.id", ondelete="RESTRICT", name="fk_customer_referrals_referrer_coupon"), nullable=True)
    referred_coupon_id: Mapped[str | None] = mapped_column(String(40), ForeignKey(
        "marketing_coupons.id", ondelete="RESTRICT", name="fk_customer_referrals_referred_coupon"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
