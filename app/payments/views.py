"""Instant Cycle 2 response models for price, payment, refunds and
cancellation — shared by the customer, worker and Operations contracts.
Money is integer minor units + ISO 4217 currency. No provider secret,
signature, payer contact data or raw provider payload is ever exposed."""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, SerializerFunctionWrapHandler, field_serializer, model_serializer
from sqlalchemy.orm import Session

from app.jobs.models import Job
from app.payments.models import Payment, PaymentAttempt, Refund


def _utc(value: datetime) -> str:
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class BookingPrice(BaseModel):
    """The price frozen on the booking at creation (never recomputed)."""

    currency: str
    subtotal_minor: int
    gst_rate_bps: int
    gst_minor: int
    total_minor: int
    status: str  # `provisional` (placeholder, not Owner-approved) | `final`
    # T-M1b (contract E-37/E-42): the 50/50 split frozen with the price; null for a job priced before the split.
    advance_minor: int | None = None
    balance_minor: int | None = None
    split_rule: str | None = None
    # Contract 17.2 (E-363; additive): a coupon's discount and the total the customer pays; OMITTED without a coupon.
    discount_minor: int | None = None
    total_after_discount_minor: int | None = None

    @model_serializer(mode="wrap")
    def _omit_discount_when_absent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self.discount_minor is None:
            data.pop("discount_minor", None)
            data.pop("total_after_discount_minor", None)
        return data


def booking_price(job: Job) -> BookingPrice | None:
    if job.total_minor is None:
        return None
    discount = getattr(job, "discount_minor", None)
    return BookingPrice(currency=job.price_currency or "", subtotal_minor=job.subtotal_minor or 0,
                        gst_rate_bps=job.gst_rate_bps or 0, gst_minor=job.gst_minor or 0,
                        total_minor=job.total_minor, status=job.price_status or "",
                        advance_minor=job.advance_minor, balance_minor=job.balance_minor,
                        split_rule="50_50_v1" if job.advance_minor is not None else None,
                        discount_minor=discount,
                        total_after_discount_minor=None if discount is None else job.total_minor - discount)


class BookingPayment(BaseModel):
    """The customer's view of the booking's payment."""

    status: str  # created | captured | partially_refunded | refunded | cancelled
    kind: str = "advance"  # T-M1b: advance | balance | extra
    amount_minor: int
    refunded_minor: int
    currency: str


def _payment(session: Session | None, job: Job) -> Payment | None:
    if session is None:
        return None
    from sqlalchemy import select

    return session.scalar(select(Payment).where(Payment.job_id == job.id, Payment.kind == "advance")
                          .order_by(Payment.sequence).limit(1))


def booking_payment(session: Session | None, job: Job) -> BookingPayment | None:
    payment = _payment(session, job)
    if payment is None:
        return None
    return BookingPayment(status=payment.status, kind=payment.kind, amount_minor=payment.amount_minor,
                          refunded_minor=payment.refunded_minor, currency=payment.currency)


class CheckoutPayment(BaseModel):
    """What a client needs to open the provider checkout for a booking
    awaiting payment. `key_id` is the provider's PUBLIC key id."""

    payment_id: str
    kind: str = "advance"  # T-M1b: advance | balance | extra
    provider: str
    provider_order_id: str
    key_id: str
    amount_minor: int
    currency: str
    status: str
    # Owner decision: pay before this, or the booking is cancelled (`payment_expired`).
    expires_at: datetime

    @field_serializer("expires_at")
    def _expires_utc(self, value: datetime) -> str:
        return _utc(value)


def checkout_from(payment: Payment, key_id: str) -> CheckoutPayment:
    return CheckoutPayment(payment_id=payment.id, kind=payment.kind, provider=payment.provider, provider_order_id=payment.provider_order_id,
                           key_id=key_id, amount_minor=payment.amount_minor, currency=payment.currency,
                           status=payment.status, expires_at=payment.expires_at)


# Set by `create_app` from the configured provider (its public key id); the
# booking response carries it with the order.
CHECKOUT_KEY_IDS: dict[str, str] = {}


def checkout_payment(session: Session | None, job: Job) -> CheckoutPayment | None:
    payment = _payment(session, job)
    if payment is None:
        return None
    return checkout_from(payment, CHECKOUT_KEY_IDS.get(payment.provider, ""))


class PaymentCheckout(BaseModel):
    """The provider checkout of one payment (contract E-42/E-43). `key_id` is the provider's PUBLIC key id."""

    key_id: str
    order_id: str
    amount_minor: int


class JobPaymentItem(BaseModel):
    """T-M2 (contract v0.6 E-42, handover 10F/10G): one entry of the job's `payments[]` (kinds advance, balance,
    extra). The E-42 fields plus the E-43 ones (`currency`, `status`, `expires_at`); `checkout` only while the
    payment awaits the customer (`created`), otherwise null."""

    id: str
    kind: str
    status: str
    amount_minor: int
    currency: str
    provider_order_id: str
    expires_at: datetime
    checkout: PaymentCheckout | None

    @field_serializer("expires_at")
    def _expires_utc(self, value: datetime) -> str:
        return _utc(value)


KIND_ORDER = {"advance": 0, "balance": 1, "extra": 2}


def job_payments(session: Session | None, job: Job) -> list[JobPaymentItem] | None:
    """Every payment of the job: advance, then balance, then extra (each by sequence). None when the job has none,
    so a booking without a payment keeps its earlier shape."""
    if session is None:
        return None
    from sqlalchemy import select

    rows = sorted(session.scalars(select(Payment).where(Payment.job_id == job.id)),
                  key=lambda p: (KIND_ORDER.get(p.kind, len(KIND_ORDER)), p.sequence, p.id))
    if not rows:
        return None
    return [JobPaymentItem(
        id=p.id, kind=p.kind, status=p.status, amount_minor=p.amount_minor, currency=p.currency,
        provider_order_id=p.provider_order_id, expires_at=p.expires_at,
        checkout=PaymentCheckout(key_id=CHECKOUT_KEY_IDS.get(p.provider, ""), order_id=p.provider_order_id,
                                 amount_minor=p.amount_minor) if p.status == "created" else None)
        for p in rows]


class Cancellation(BaseModel):
    cancelled_at: datetime
    reason: str
    cancelled_by: str  # customer | operations | system
    fee_minor: int

    @field_serializer("cancelled_at")
    def _as_utc(self, value: datetime) -> str:
        return _utc(value)


def cancellation(job: Job) -> Cancellation | None:
    if job.cancelled_at is None:
        return None
    return Cancellation(cancelled_at=job.cancelled_at, reason=job.cancellation_reason or "",
                        cancelled_by=job.cancelled_by_type or "", fee_minor=job.cancellation_fee_minor or 0)


# --- Operations --------------------------------------------------------------------------------------


class RefundResponse(BaseModel):
    id: str
    payment_id: str
    provider_refund_id: str | None
    amount_minor: int
    reason: str
    status: str
    requested_by_type: str
    requested_by_id: str | None
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _as_utc(self, value: datetime) -> str:
        return _utc(value)

    @classmethod
    def of(cls, refund: Refund) -> "RefundResponse":
        return cls(id=refund.id, payment_id=refund.payment_id, provider_refund_id=refund.provider_refund_id,
                   amount_minor=refund.amount_minor, reason=refund.reason, status=refund.status,
                   requested_by_type=refund.requested_by_type, requested_by_id=refund.requested_by_id,
                   created_at=refund.created_at, updated_at=refund.updated_at)


class PaymentAttemptResponse(BaseModel):
    id: int
    source: str
    provider_payment_id: str | None
    signature_verified: bool
    outcome: str
    error_code: str | None
    created_at: datetime

    @field_serializer("created_at")
    def _as_utc(self, value: datetime) -> str:
        return _utc(value)

    @classmethod
    def of(cls, attempt: PaymentAttempt) -> "PaymentAttemptResponse":
        return cls(id=attempt.id, source=attempt.source, provider_payment_id=attempt.provider_payment_id,
                   signature_verified=attempt.signature_verified, outcome=attempt.outcome,
                   error_code=attempt.error_code, created_at=attempt.created_at)


class OperationsPaymentResponse(BaseModel):
    id: str
    job_id: str
    provider: str
    provider_order_id: str
    provider_payment_id: str | None
    amount_minor: int
    refunded_minor: int
    refundable_minor: int
    currency: str
    status: str
    captured_at: datetime | None
    created_at: datetime
    updated_at: datetime
    refunds: list[RefundResponse]
    attempts: list[PaymentAttemptResponse]

    @field_serializer("captured_at", "created_at", "updated_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return _utc(value) if value is not None else None
