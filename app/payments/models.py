"""Payment persistence (Instant Cycle 2, Migration Batch A).

- `payments`: ONE provider order per job, kind and sequence (T-M1b: advance, balance, extra). Money
  is integer minor units plus an ISO 4217 currency; the amount is the job's
  frozen `total_minor` and never changes.
- `payment_attempts`: APPEND-ONLY record of every confirmation we received
  for an order — the customer's checkout callback (`client`) or a provider
  webhook (`webhook`) — with whether its signature verified and the outcome.
  No raw provider payload is stored (it can carry the payer's contact data).
- `refunds`: money returned against a captured payment. The sum of
  non-failed refunds never exceeds the payment (service-enforced under a
  row lock on the payment).
- `payment_webhook_events`: one row per provider webhook event id, so a
  redelivered event is acknowledged without being processed twice.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, in_values


class PaymentStatus(StrEnum):
    CREATED = "created"  # order created, awaiting the customer
    CAPTURED = "captured"  # paid
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"
    CANCELLED = "cancelled"  # the booking was cancelled before any payment was confirmed


class PaymentKind(StrEnum):
    """T-M1b (contract section 8): a job has up to one payment per kind and sequence."""

    ADVANCE = "advance"  # 50% at booking (dispatch only after it is captured)
    BALANCE = "balance"  # 50% after arrival and scope confirmation, before work starts (T-M3)
    EXTRA = "extra"  # itemised extra work the customer approved (T-M3)


class AttemptSource(StrEnum):
    CLIENT = "client"  # the customer's checkout callback (`/payment/verify`)
    WEBHOOK = "webhook"
    RECONCILIATION = "reconciliation"  # the expiry run asked the provider (`app/payments/expiry.py`)


class AttemptOutcome(StrEnum):
    CAPTURED = "captured"  # this attempt confirmed the payment
    DUPLICATE = "duplicate"  # the payment was already confirmed (same provider payment)
    FAILED = "failed"  # the provider reported a failed payment
    SIGNATURE_INVALID = "signature_invalid"
    AMOUNT_MISMATCH = "amount_mismatch"
    PAYMENT_MISMATCH = "payment_mismatch"  # a different provider payment than the one already captured
    LATE_CAPTURE = "late_capture"  # paid after the booking was cancelled: refunded in full
    # Owner decision: only a CONFIRMED capture moves a booking on. A valid
    # checkout signature whose payment the provider does not (yet) report as
    # captured waits for the provider's `payment.captured` webhook.
    CAPTURE_PENDING = "capture_pending"


class RefundStatus(StrEnum):
    PENDING = "pending"
    PROCESSED = "processed"
    FAILED = "failed"


class RefundReason(StrEnum):
    CANCELLATION = "cancellation"
    LATE_CAPTURE = "late_capture"
    SERVICE_ISSUE = "service_issue"
    DUPLICATE_PAYMENT = "duplicate_payment"
    GOODWILL = "goodwill"
    OTHER = "other"


class RequesterType(StrEnum):
    CUSTOMER = "customer"
    OPERATIONS = "operations"
    SYSTEM = "system"


class Payment(TimestampMixin, Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in PaymentStatus]), name="status_valid"),
        CheckConstraint("provider IN ('mock', 'razorpay', 'cashfree')", name="provider_valid"),
        CheckConstraint(in_values("kind", [k.value for k in PaymentKind]), name="kind_valid"),
        CheckConstraint("sequence >= 1", name="sequence_positive"),
        # T-M1b: one payment per kind and sequence for a job (it was one per job).
        UniqueConstraint("job_id", "kind", "sequence", name="uq_payments_job_id_kind_sequence"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("refunded_minor >= 0 AND refunded_minor <= amount_minor", name="refunded_within_amount"),
        # Captured (or refunded after capture) exactly when the provider payment is known.
        CheckConstraint("(status IN ('captured', 'partially_refunded', 'refunded')) = "
                        "(provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)", name="capture_recorded"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # One order per job. RESTRICT: a job with money attached can't be deleted.
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="advance", default="advance")
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1", default=1)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    receipt: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When an unpaid order's booking expires (created + INSTANT_PAYMENT_EXPIRY_MINUTES, frozen).
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Sum of the non-failed refunds (kept with the row the refund locks).
    refunded_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0", default=0)


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        CheckConstraint(in_values("source", [s.value for s in AttemptSource]), name="source_valid"),
        CheckConstraint(in_values("outcome", [o.value for o in AttemptOutcome]), name="outcome_valid"),
        Index("ix_payment_attempts_payment_id_id", "payment_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payment_id: Mapped[str] = mapped_column(String(64), ForeignKey("payments.id", ondelete="RESTRICT"),
                                            nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signature_verified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Refund(TimestampMixin, Base):
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint(in_values("status", [s.value for s in RefundStatus]), name="status_valid"),
        CheckConstraint(in_values("reason", [r.value for r in RefundReason]), name="reason_valid"),
        CheckConstraint(in_values("requested_by_type", [r.value for r in RequesterType]),
                        name="requested_by_type_valid"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("requested_by_type = 'system' OR requested_by_id IS NOT NULL", name="requester_identified"),
        Index("ix_refunds_payment_id_created_at", "payment_id", "created_at"),
        # Operations refunds are idempotent per payment + Idempotency-Key.
        Index("uq_refunds_payment_id_idempotency_key", "payment_id", "idempotency_key", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payment_id: Mapped[str] = mapped_column(String(64), ForeignKey("payments.id", ondelete="RESTRICT"),
                                            nullable=False)
    provider_refund_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_by_type: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_by_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class PaymentWebhookEvent(Base):
    __tablename__ = "payment_webhook_events"
    __table_args__ = (
        CheckConstraint("provider IN ('mock', 'razorpay', 'cashfree')", name="provider_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # What processing did: `processed`, `ignored` (unknown event / order) or `rejected`.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
