"""Payments (Instant Cycle 2, Migration Batch A): one provider order per
priced booking, its confirmation (checkout callback or webhook), and refunds.

Flow (INSTANT_PAYMENTS_ENABLED):

    create package booking ──► PAYMENT_PENDING + order (`payments.created`, `expires_at`)
        checkout callback (signature + the provider's own record of the payment)
        or webhook (`payment.captured`/`order.paid`)
    ──► payment `captured` + job PAYMENT_PENDING -> REQUESTED (`payment_captured`)

Rules:
- Owner decision: a booking moves on (and so can be dispatched) only on a
  CONFIRMED capture — a signed provider webhook, or the provider reporting
  the payment `captured` when asked server-to-server. A valid checkout
  signature alone is `capture_pending`: the booking keeps waiting.
- Owner decision: an unpaid order expires `INSTANT_PAYMENT_EXPIRY_MINUTES`
  after creation (`expires_at`, frozen). `app/payments/expiry.py` cancels
  expired bookings (system, `payment_expired`) after asking the provider
  whether the order was paid after all. A confirmation that arrives before
  that is honoured; one after it is a late capture (refunded in full).
- The amount is the job's FROZEN `total_minor`; it is never recomputed.
- Every confirmation we receive is recorded in the append-only
  `payment_attempts`, accepted or not. A payment is captured once; a replay
  of the same provider payment is a `duplicate`; another provider payment for
  the same order is a `payment_mismatch` for Operations, never a second capture.
- A payment confirmed after its booking was cancelled is captured and then
  refunded in full at once (`late_capture`).
- Refunds lock the payment row; the sum of non-failed refunds never exceeds
  the payment. The provider is called inside the request's transaction: a
  provider failure is a 503 and nothing is written.
- Webhooks: signature first (HMAC of the raw body), then idempotency on the
  provider's event id (`payment_webhook_events`); a redelivery is answered
  200 without being processed again. No raw payload is stored.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM, JobActor, JobEventType
from app.jobs.models import Job
from app.jobs.transitions import compare_and_set
from app.payments.models import (
    PaymentKind,
    AttemptOutcome, AttemptSource, Payment, PaymentAttempt, PaymentStatus, PaymentWebhookEvent, Refund,
    RefundReason, RefundStatus, RequesterType,
)
from app.payments.provider import PaymentProvider, PaymentProviderError, ProviderPayment

CAPTURED_STATES = frozenset({PaymentStatus.CAPTURED.value, PaymentStatus.PARTIALLY_REFUNDED.value,
                             PaymentStatus.REFUNDED.value})
PROVIDER_UNAVAILABLE = "The payment provider is unavailable. Please try again."


def _provider_unavailable() -> ApiError:
    return ApiError(ErrorCode.UNAVAILABLE, PROVIDER_UNAVAILABLE)


# --- Reads ------------------------------------------------------------------------------------------


def payment_for_job(db: Session, job_id: str, kind: str = PaymentKind.ADVANCE.value) -> Payment | None:
    """The job's payment of `kind` (default: the advance paid at booking; the first sequence)."""
    return db.scalar(select(Payment).where(Payment.job_id == job_id, Payment.kind == kind)
                     .order_by(Payment.sequence).limit(1))


def refunds_for(db: Session, payment_id: str) -> list[Refund]:
    return list(db.scalars(select(Refund).where(Refund.payment_id == payment_id)
                           .order_by(Refund.created_at, Refund.id)))


def attempts_for(db: Session, payment_id: str) -> list[PaymentAttempt]:
    return list(db.scalars(select(PaymentAttempt).where(PaymentAttempt.payment_id == payment_id)
                           .order_by(PaymentAttempt.id)))


def load_payment(db: Session, payment_id: str) -> Payment:
    payment = db.get(Payment, payment_id)
    if payment is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Payment not found.")
    return payment


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite returns naive UTC


def is_expired(payment: Payment, now: datetime) -> bool:
    """An order still awaiting payment past its `expires_at`."""
    return payment.status == PaymentStatus.CREATED.value and now >= _aware(payment.expires_at)


def _lock_job(db: Session, job_id: str) -> Job | None:
    return db.scalar(select(Job).where(Job.id == job_id).with_for_update(of=Job)
                     .execution_options(populate_existing=True))


def _locked(db: Session, payment_id: str) -> Payment:
    payment = db.scalar(select(Payment).where(Payment.id == payment_id).with_for_update()
                        .execution_options(populate_existing=True))
    if payment is None:  # pragma: no cover - callers pass an existing id
        raise ApiError(ErrorCode.NOT_FOUND, "Payment not found.")
    return payment


# --- Order -------------------------------------------------------------------------------------------


RESERVED = "reserved:"  # provider_order_id of a payment whose provider order is not created yet (same transaction only)


def _receipt(job: Job, kind: PaymentKind, sequence: int) -> str:
    """Unique per payment and at most 40 characters (Razorpay's limit). The advance keeps the job id (as before);
    the other kinds use a short digest of job, kind and sequence."""
    if kind is PaymentKind.ADVANCE and sequence == 1:
        return job.id
    return hashlib.sha256(f"{job.id}:{kind.value}:{sequence}".encode()).hexdigest()[:32]


def open_payment(db: Session, job: Job, *, kind: PaymentKind, sequence: int, amount_minor: int,
                 provider: PaymentProvider, now: datetime, expiry_minutes: int) -> Payment:
    """The payment of `kind`/`sequence` for `job`, with its provider order. F3 (handover 10F): the key is RESERVED
    FIRST and the provider is called only afterwards.

    1. An existing payment of this job, kind and sequence is returned as it is (a replay): the provider is not
       called again.
    2. Otherwise a `payments` row is inserted and flushed BEFORE the provider is called. The unique index on
       (job, kind, sequence) makes a concurrent request for the same payment WAIT (PostgreSQL) until this
       transaction ends, and then fail on the index, so at most one request ever calls the provider.
    3. The provider order is created and written onto the reserved row. A provider failure is a 503 and the caller
       rolls the whole request back, reservation included.

    The amount is the job's frozen share (advance or balance), never taken from a client."""
    if job.price_currency is None or amount_minor <= 0:  # pragma: no cover - guarded by the caller
        raise RuntimeError("A payment needs the job's frozen price and a positive amount.")
    existing = payment_for_job(db, job.id, kind.value) if sequence == 1 else db.scalar(
        select(Payment).where(Payment.job_id == job.id, Payment.kind == kind.value, Payment.sequence == sequence))
    if existing is not None:
        return existing
    payment = Payment(id=f"pay-{uuid4().hex}", job_id=job.id, kind=kind.value, sequence=sequence,
                      provider=provider.name, provider_order_id=f"{RESERVED}{uuid4().hex}",
                      receipt=_receipt(job, kind, sequence), amount_minor=amount_minor, currency=job.price_currency,
                      status=PaymentStatus.CREATED.value, refunded_minor=0,
                      expires_at=now + timedelta(minutes=expiry_minutes), created_at=now, updated_at=now)
    try:
        with db.begin_nested():  # the reservation: a concurrent duplicate fails here, on the unique index
            db.add(payment)
            db.flush()
    except IntegrityError:
        winner = db.scalar(select(Payment).where(Payment.job_id == job.id, Payment.kind == kind.value,
                                                 Payment.sequence == sequence))
        if winner is None or winner.provider_order_id.startswith(RESERVED):  # not the key, or still being made
            raise ApiError(ErrorCode.CONFLICT, "This payment is already being created.",
                           details={"reason": "payment_in_progress"}) from None
        return winner
    try:
        order = provider.create_order(amount_minor, job.price_currency, receipt=payment.receipt,
                                      notes={"job_id": job.id, "kind": kind.value, "sequence": str(sequence)})
    except PaymentProviderError:
        raise _provider_unavailable() from None
    payment.provider_order_id = order.id
    payment.amount_minor, payment.currency = order.amount_minor, order.currency
    db.flush()
    return payment


def open_advance_payment(db: Session, job: Job, provider: PaymentProvider, now: datetime,
                         expiry_minutes: int) -> Payment:
    """The booking's advance order: 50% of the frozen total (a job priced before the split pays its whole total)."""
    amount = job.advance_minor if job.advance_minor is not None else job.total_minor
    return open_payment(db, job, kind=PaymentKind.ADVANCE, sequence=1, amount_minor=amount or 0, provider=provider,
                        now=now, expiry_minutes=expiry_minutes)


def open_balance_payment(db: Session, job: Job, provider: PaymentProvider, now: datetime,
                         expiry_minutes: int) -> Payment:
    """The balance order (50% after arrival and scope confirmation, before work starts). Needs the advance captured and
    a frozen balance; one balance per job (sequence 1). The routes that call this are T-M3 (E-72/E-74)."""
    advance = payment_for_job(db, job.id, PaymentKind.ADVANCE.value)
    if advance is None or advance.captured_at is None:
        raise ApiError(ErrorCode.CONFLICT, "The advance has not been paid.", details={"reason": "advance_not_captured"})
    if not job.balance_minor:
        raise ApiError(ErrorCode.CONFLICT, "This booking has no balance to pay.", details={"reason": "no_balance"})
    return open_payment(db, job, kind=PaymentKind.BALANCE, sequence=1, amount_minor=job.balance_minor,
                        provider=provider, now=now, expiry_minutes=expiry_minutes)


def job_payments_by_kind(db: Session, job_id: str) -> list[Payment]:
    """Every payment of the job: advance, then balance, then extra (each by sequence)."""
    order = {PaymentKind.ADVANCE.value: 0, PaymentKind.BALANCE.value: 1, PaymentKind.EXTRA.value: 2}
    return sorted(db.scalars(select(Payment).where(Payment.job_id == job_id)),
                  key=lambda p: (order.get(p.kind, 9), p.sequence, p.id))


def payments_of_kind(db: Session, job_id: str, kind: PaymentKind) -> list[Payment]:
    return list(db.scalars(select(Payment).where(Payment.job_id == job_id, Payment.kind == kind.value)
                           .order_by(Payment.sequence)))


def is_paid(payment: Payment) -> bool:
    """Money is held for this payment: captured and not refunded in full (a late capture of a cancelled order is refunded at
    once, so it is NOT paid; a partly refunded payment still is)."""
    return payment.captured_at is not None and payment.refunded_minor < payment.amount_minor


def balance_captured(db: Session, job_id: str) -> bool:
    """T-M3 (E-75): the job's balance has been paid (any balance order, whatever its sequence)."""
    return any(is_paid(p) for p in payments_of_kind(db, job_id, PaymentKind.BALANCE))


def reissue_if_expired(db: Session, job: Job, kind: PaymentKind, provider: PaymentProvider, now: datetime,
                       expiry_minutes: int) -> Payment | None:
    """T-M3 (E-74, D5): when the LAST order of `kind` expired unpaid, mark it `cancelled` and open the next one (the
    same frozen amount; sequence + 1). Returns the new payment, or None when there is nothing to re-issue (no order, a
    live order, or already paid). Concurrent requests for the same re-issue: the unique (job, kind, sequence) index lets
    one create it; the other gets 409 `payment_in_progress`."""
    orders = payments_of_kind(db, job.id, kind)
    if not orders or any(is_paid(p) for p in orders):
        return None
    last = orders[-1]
    if not (last.status == PaymentStatus.CREATED.value and is_expired(last, now)):
        return None
    if kind is PaymentKind.BALANCE:
        amount = job.balance_minor or 0
    else:  # an extra order's amount is the approved total it was created for: the same amount again
        amount = last.amount_minor
    if amount <= 0:
        return None
    last = _locked(db, last.id)
    if last.status != PaymentStatus.CREATED.value:  # somebody else just changed it
        return None
    last.status, last.updated_at = PaymentStatus.CANCELLED.value, now
    db.flush()
    fresh = open_payment(db, job, kind=kind, sequence=last.sequence + 1, amount_minor=amount, provider=provider,
                         now=now, expiry_minutes=expiry_minutes)
    if kind is PaymentKind.EXTRA:  # the approved items move to the new order
        from app.extra_work.service import move_items_to_payment

        move_items_to_payment(db, last.id, fresh.id, now)
    return fresh

# --- Confirmation ------------------------------------------------------------------------------------


def _attempt(db: Session, payment: Payment, source: AttemptSource, provider_payment_id: str | None,
             verified: bool, outcome: AttemptOutcome, now: datetime, error_code: str | None = None) -> None:
    db.add(PaymentAttempt(payment_id=payment.id, source=source.value, provider_payment_id=provider_payment_id,
                          signature_verified=verified, outcome=outcome.value, error_code=error_code,
                          created_at=now))
    db.flush()


@dataclass(frozen=True)
class Confirmation:
    payment: Payment
    outcome: AttemptOutcome


def confirm_payment(db: Session, payment_id: str, provider_payment_id: str, *, source: AttemptSource,
                    amount_minor: int | None, currency: str | None, now: datetime, actor: JobActor,
                    provider: PaymentProvider) -> Confirmation:
    """A provider payment the caller has already authenticated (checkout
    signature or webhook signature) whose capture is CONFIRMED (webhook, or
    the provider's own record). Idempotent; see the module rules. Locks the
    job, then the payment — the order cancellation uses, so the two never
    deadlock."""
    job = _lock_job(db, load_payment(db, payment_id).job_id)
    payment = _locked(db, payment_id)
    if (amount_minor is not None and amount_minor != payment.amount_minor) or (
            currency is not None and currency != payment.currency):
        _attempt(db, payment, source, provider_payment_id, True, AttemptOutcome.AMOUNT_MISMATCH, now)
        return Confirmation(payment, AttemptOutcome.AMOUNT_MISMATCH)
    if payment.status in CAPTURED_STATES:
        outcome = (AttemptOutcome.DUPLICATE if payment.provider_payment_id == provider_payment_id
                   else AttemptOutcome.PAYMENT_MISMATCH)
        _attempt(db, payment, source, provider_payment_id, True, outcome, now)
        return Confirmation(payment, outcome)

    was_cancelled = payment.status == PaymentStatus.CANCELLED.value
    payment.status = PaymentStatus.CAPTURED.value
    payment.provider_payment_id = provider_payment_id
    payment.captured_at = now
    payment.updated_at = now
    db.flush()
    if was_cancelled:
        # Paid after the booking was cancelled: keep nothing — refund in full now.
        _attempt(db, payment, source, provider_payment_id, True, AttemptOutcome.LATE_CAPTURE, now)
        create_refund(db, payment.id, payment.amount_minor, RefundReason.LATE_CAPTURE, RequesterType.SYSTEM, None,
                      None, provider, now)
        return Confirmation(payment, AttemptOutcome.LATE_CAPTURE)

    if payment.kind == PaymentKind.EXTRA.value:  # T-M3 (E-82): the approved extra-work items are now paid
        from app.extra_work.service import mark_collected

        mark_collected(db, payment.id, now)
    if job is not None and job.status == JobStatus.PAYMENT_PENDING.value:
        compare_and_set(db, job, expected=JobStatus.PAYMENT_PENDING, target=JobStatus.REQUESTED, now=now, actor=actor,
                        event_type=JobEventType.PAYMENT_CAPTURED,
                        metadata={"payment_id": payment.id, "source": source.value})
    _attempt(db, payment, source, provider_payment_id, True, AttemptOutcome.CAPTURED, now)
    return Confirmation(payment, AttemptOutcome.CAPTURED)


def verify_checkout(db: Session, job: Job, provider: PaymentProvider, provider_order_id: str,
                    provider_payment_id: str, signature: str, now: datetime, actor: JobActor) -> Confirmation:
    """The customer's checkout callback. 409 when the booking has no order;
    422 when the order is not this booking's; an invalid signature is
    recorded (committed) and then refused with 422 `signature_invalid`.

    A valid signature is then CONFIRMED with the provider (Owner decision):
    captured → the capture; failed → `failed`; anything else (authorized,
    created) → `capture_pending` (the booking waits for the webhook); the
    provider unreachable → 503 and nothing is written (the client retries)."""
    payment = payment_for_job(db, job.id)
    if payment is None:
        raise ApiError(ErrorCode.CONFLICT, "This booking has no payment to verify.")
    if provider_order_id != payment.provider_order_id:
        # T-M3 (E-74, E-82): the order may be the booking's balance or an extra order, not only its advance.
        other = db.scalar(select(Payment).where(Payment.job_id == job.id,
                                                Payment.provider_order_id == provider_order_id))
        if other is None:
            raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
                "loc": ["body", "provider_order_id"], "msg": "This order does not belong to the booking.",
                "type": "order_mismatch"}])
        payment = other
    if not provider.verify_payment_signature(provider_order_id, provider_payment_id, signature):
        _attempt(db, payment, AttemptSource.CLIENT, provider_payment_id, False, AttemptOutcome.SIGNATURE_INVALID,
                 now)
        db.commit()  # keep the audit record of the refused attempt
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
            "loc": ["body", "signature"], "msg": "The payment signature is not valid.", "type": "signature_invalid"}])
    if payment.status in CAPTURED_STATES:  # already confirmed: a replay or another payment (no provider call)
        if provider.name == "cashfree" and provider_payment_id == payment.provider_order_id:
            provider_payment_id = payment.provider_payment_id or provider_payment_id  # the callback names the order
        return confirm_payment(db, payment.id, provider_payment_id, source=AttemptSource.CLIENT, amount_minor=None,
                               currency=None, now=now, actor=actor, provider=provider)
    try:
        reported = provider.fetch_payment(provider_payment_id)
    except PaymentProviderError:
        raise _provider_unavailable() from None
    return confirm_reported(db, payment, reported, AttemptSource.CLIENT, now, actor, provider)


def confirm_reported(db: Session, payment: Payment, reported: ProviderPayment, source: AttemptSource,
                     now: datetime, actor: JobActor, provider: PaymentProvider) -> Confirmation:
    """Act on the provider's own record of a payment of this order."""
    if reported.order_id is not None and reported.order_id != payment.provider_order_id:
        _attempt(db, payment, source, reported.id, True, AttemptOutcome.PAYMENT_MISMATCH, now)
        return Confirmation(payment, AttemptOutcome.PAYMENT_MISMATCH)
    if reported.captured:
        return confirm_payment(db, payment.id, reported.id, source=source, amount_minor=reported.amount_minor,
                               currency=reported.currency, now=now, actor=actor, provider=provider)
    outcome = AttemptOutcome.FAILED if reported.status == "failed" else AttemptOutcome.CAPTURE_PENDING
    _attempt(db, payment, source, reported.id, True, outcome, now,
             error_code=f"provider_status:{reported.status}"[:64])
    return Confirmation(payment, outcome)


def cancel_order_if_unpaid(db: Session, payment_id: str, now: datetime) -> None:
    """T-M3: an order of ANY kind still awaiting payment is marked `cancelled` when its booking is cancelled (a later
    capture of it is refunded in full, as for the advance)."""
    payment = _locked(db, payment_id)
    if payment.status == PaymentStatus.CREATED.value:
        payment.status = PaymentStatus.CANCELLED.value
        payment.updated_at = now
        db.flush()


def cancel_unpaid(db: Session, job_id: str, now: datetime) -> Payment | None:
    """The booking was cancelled: an order still awaiting payment is marked
    `cancelled` (a later capture of it is refunded in full)."""
    payment = payment_for_job(db, job_id)
    if payment is None:
        return None
    payment = _locked(db, payment.id)
    if payment.status == PaymentStatus.CREATED.value:
        payment.status = PaymentStatus.CANCELLED.value
        payment.updated_at = now
        db.flush()
    return payment


# --- Refunds -----------------------------------------------------------------------------------------


def refundable_minor(payment: Payment) -> int:
    return payment.amount_minor - payment.refunded_minor if payment.status in CAPTURED_STATES else 0


def create_refund(db: Session, payment_id: str, amount_minor: int, reason: RefundReason,
                  requested_by_type: RequesterType, requested_by_id: str | None, idempotency_key: str | None,
                  provider: PaymentProvider, now: datetime) -> Refund:
    """A refund of `amount_minor` against a captured payment, under a lock on
    the payment row. 409 when nothing (or less than asked) is refundable.
    Operations refunds are idempotent per payment + key (a replay with the
    same amount and reason returns the original; different ones are 409)."""
    payment = _locked(db, payment_id)
    if idempotency_key is not None:
        existing = db.scalar(select(Refund).where(Refund.payment_id == payment.id,
                                                  Refund.idempotency_key == idempotency_key))
        if existing is not None:
            if existing.amount_minor != amount_minor or existing.reason != reason.value:
                raise ApiError(ErrorCode.CONFLICT, "This idempotency key was used for a different refund.",
                               details={"idempotency_key": idempotency_key})
            return existing
    if payment.status not in CAPTURED_STATES:
        raise ApiError(ErrorCode.CONFLICT, "Only a captured payment can be refunded.",
                       details={"payment_status": payment.status})
    available = refundable_minor(payment)
    if amount_minor > available:
        raise ApiError(ErrorCode.CONFLICT, "The refund exceeds the refundable amount.",
                       details={"refundable_minor": available})
    # F3 (handover 10F): the refund is RESERVED FIRST (row inserted, amount booked on the payment, both under the
    # payment lock), and the provider is called only afterwards. A concurrent request for the same payment waits on
    # the lock and then sees the booked amount / the keyed refund, so the provider is never asked twice for it. A
    # provider failure is a 503 and the caller rolls the reservation back.
    refund_id = f"rfd-{uuid4().hex}"
    refund = Refund(id=refund_id, payment_id=payment.id, provider_refund_id=None, amount_minor=amount_minor,
                    reason=reason.value, status=RefundStatus.PENDING.value, requested_by_type=requested_by_type.value,
                    requested_by_id=requested_by_id, idempotency_key=idempotency_key, created_at=now, updated_at=now)
    db.add(refund)
    payment.refunded_minor += amount_minor
    payment.status = (PaymentStatus.REFUNDED if payment.refunded_minor == payment.amount_minor
                      else PaymentStatus.PARTIALLY_REFUNDED).value
    payment.updated_at = now
    db.flush()
    try:
        result = provider.create_refund(payment.provider_payment_id or "", amount_minor, receipt=refund_id)
    except PaymentProviderError:
        raise _provider_unavailable() from None
    refund.provider_refund_id = result.id
    refund.status = (RefundStatus.PROCESSED if result.status == "processed" else RefundStatus.PENDING).value
    db.flush()
    return refund


def _refund_outcome(db: Session, provider_refund_id: str, processed: bool, now: datetime) -> bool:
    """A provider's final word on a refund. A failed refund gives its amount
    back to the payment's refundable balance. False: unknown refund."""
    refund = db.scalar(select(Refund).where(Refund.provider_refund_id == provider_refund_id))
    if refund is None:
        return False
    if refund.status != RefundStatus.PENDING.value:
        return True  # already final
    payment = _locked(db, refund.payment_id)
    refund.status = (RefundStatus.PROCESSED if processed else RefundStatus.FAILED).value
    refund.updated_at = now
    if not processed:
        payment.refunded_minor -= refund.amount_minor
        payment.status = (PaymentStatus.CAPTURED if payment.refunded_minor == 0
                          else PaymentStatus.PARTIALLY_REFUNDED).value
        payment.updated_at = now
    db.flush()
    return True


# --- Webhooks ----------------------------------------------------------------------------------------

CAPTURE_EVENTS = frozenset({"payment.captured", "order.paid"})


@dataclass(frozen=True)
class WebhookResult:
    event_id: str
    event_type: str
    outcome: str  # processed | ignored | duplicate


def _entity(payload: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    section = payload.get("payload")
    item = section.get(name) if isinstance(section, Mapping) else None
    entity = item.get("entity") if isinstance(item, Mapping) else None
    return entity if isinstance(entity, Mapping) else {}


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= 64 else None


def handle_webhook(db: Session, provider: PaymentProvider, raw_body: bytes, signature: str | None,
                   event_id: str | None, now: datetime, *, settings: Any = None) -> WebhookResult:
    """401 for a missing/invalid signature (nothing recorded: the body can't
    be trusted); 422 for a body that isn't a JSON event. Then idempotent on
    the event id (the provider's `X-Razorpay-Event-Id`, or the body's hash
    when absent)."""
    if not signature or not provider.verify_webhook_signature(raw_body, signature):
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid webhook signature.")
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        payload = None
    translate = getattr(provider, "translate_webhook", None)
    if translate is not None and isinstance(payload, Mapping):  # Cashfree: its event as the shape read below
        payload = translate(payload)
    if not isinstance(payload, Mapping) or not isinstance(payload.get("event"), str):
        raise ApiError(ErrorCode.VALIDATION, "The webhook body is not a payment event.")
    event_type = str(payload["event"])[:64]
    key = (event_id or "").strip()[:128] or f"sha256:{hashlib.sha256(raw_body).hexdigest()}"
    if db.scalar(select(PaymentWebhookEvent.id).where(PaymentWebhookEvent.provider_event_id == key)) is not None:
        return WebhookResult(key, event_type, "duplicate")

    outcome = _process(db, provider, event_type, payload, now, settings)
    try:
        with db.begin_nested():
            db.add(PaymentWebhookEvent(provider=provider.name, provider_event_id=key, event_type=event_type,
                                       outcome=outcome, received_at=now))
            db.flush()
    except IntegrityError:  # a concurrent delivery of the same event won the race
        raise ApiError(ErrorCode.CONFLICT, "This webhook event is being processed.") from None
    return WebhookResult(key, event_type, outcome)


def _process(db: Session, provider: PaymentProvider, event_type: str, payload: Mapping[str, Any],
             now: datetime, settings: Any = None) -> str:
    if event_type in CAPTURE_EVENTS or event_type == "payment.failed":
        entity = _entity(payload, "payment")
        order_id, payment_id = _str(entity.get("order_id")), _str(entity.get("id"))
        payment = (db.scalar(select(Payment).where(Payment.provider_order_id == order_id))
                   if order_id else None)
        if payment is None and settings is not None:
            # S1-T3 / S1-T4: not a job payment; maybe a partner subscription order or a ToLet order (each only while
            # its switch is on).
            handled = None
            if getattr(settings, "subscription_billing_enabled", False):
                from app.subscriptions.service import capture_from_webhook

                handled = capture_from_webhook(db, provider_order_id=order_id, payment_id=payment_id,
                                               amount=entity.get("amount"), currency=entity.get("currency"),
                                               failed=event_type == "payment.failed", now=now, settings=settings)
            if handled is None and getattr(settings, "tolet_enabled", False):
                from app.tolet.service import capture_from_webhook as tolet_capture

                handled = tolet_capture(db, provider_order_id=order_id, payment_id=payment_id,
                                        amount=entity.get("amount"), currency=entity.get("currency"),
                                        failed=event_type == "payment.failed", now=now)
            if handled is None and getattr(settings, "regular_online_payment_enabled", False):
                from app.regular_pay.service import capture_from_webhook as regular_capture  # FIN-PAY-006 E-381c

                handled = regular_capture(db, provider_order_id=order_id, payment_id=payment_id,
                                          amount=entity.get("amount"), currency=entity.get("currency"),
                                          failed=event_type == "payment.failed", now=now)
            if handled is not None:
                return handled
        if payment is None or payment_id is None:
            return "ignored"
        if event_type == "payment.failed":
            _attempt(db, payment, AttemptSource.WEBHOOK, payment_id, True, AttemptOutcome.FAILED, now,
                     error_code=_str(entity.get("error_code")))
            return "processed"
        amount = entity.get("amount")
        currency = entity.get("currency")
        confirm_payment(db, payment.id, payment_id, source=AttemptSource.WEBHOOK,
                        amount_minor=amount if isinstance(amount, int) and not isinstance(amount, bool) else -1,
                        currency=currency if isinstance(currency, str) else None, now=now, actor=SYSTEM,
                        provider=provider)
        return "processed"
    if event_type in ("refund.processed", "refund.failed"):
        refund_id = _str(_entity(payload, "refund").get("id"))
        if refund_id is None:
            return "ignored"
        return "processed" if _refund_outcome(db, refund_id, event_type == "refund.processed", now) else "ignored"
    return "ignored"
