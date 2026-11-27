"""Unpaid booking expiry (Owner decision, Cycle 2 remaining work).

A priced booking whose order is still unpaid `INSTANT_PAYMENT_EXPIRY_MINUTES`
(default 15) after it was created (`payments.expires_at`, frozen) is
cancelled by the system: reason `payment_expired`, no fee, the order marked
`cancelled` (a capture that still arrives later is refunded in full).

Before cancelling, the provider is asked whether the order was paid after
all (`order_payments`): a captured payment is confirmed instead (source
`reconciliation`), so a customer who paid in time never loses the booking
to a late webhook. If the provider can't be reached, the booking is left
for the next run.

Run by `python -m app.payments.ops expire-unpaid` (by hand or as a
scheduled job; nothing here is scheduled). Each booking is its own
transaction."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.cancellations import policy
from app.cancellations.service import cancel_job
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM
from app.jobs.models import Job
from app.payments import service
from app.payments.models import AttemptSource, Payment, PaymentStatus, RequesterType
from app.payments.provider import PaymentProvider, PaymentProviderError

EXPIRY_ACTOR_ID = "payment-expiry"
OUTCOMES = ("expired", "captured", "skipped", "provider_unavailable")


def due(db: Session, now: datetime, limit: int) -> list[str]:
    """Payment ids whose unpaid order has expired, oldest first."""
    return list(db.scalars(
        select(Payment.id).join(Job, Job.id == Payment.job_id)
        .where(Payment.status == PaymentStatus.CREATED.value, Payment.expires_at <= now,
               Job.status == JobStatus.PAYMENT_PENDING.value)
        .order_by(Payment.expires_at, Payment.id).limit(limit)))


def expire_one(db: Session, payment_id: str, now: datetime, provider: PaymentProvider) -> str:
    """`expired` | `captured` (paid after all) | `skipped` (no longer due) |
    `provider_unavailable` (left for the next run). Does not commit."""
    job = service._lock_job(db, service.load_payment(db, payment_id).job_id)
    payment = service._locked(db, payment_id)
    if job is None or job.status != JobStatus.PAYMENT_PENDING.value or not service.is_expired(payment, now):
        return "skipped"
    try:
        captured = [p for p in provider.order_payments(payment.provider_order_id) if p.captured]
    except PaymentProviderError:
        return "provider_unavailable"
    if captured:
        service.confirm_reported(db, payment, captured[0], AttemptSource.RECONCILIATION, now, SYSTEM, provider)
        return "captured"
    cancel_job(db, job.id, by=RequesterType.SYSTEM, by_id=EXPIRY_ACTOR_ID,
               reason=policy.SystemCancellationReason.PAYMENT_EXPIRED.value, now=now, provider=provider)
    return "expired"
