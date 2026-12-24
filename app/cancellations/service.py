"""Booking cancellation and no-show (Instant Cycle 2, Migration Batch A).

    PAYMENT_PENDING | REQUESTED | VALIDATED | READY_FOR_DISPATCH | OFFERED |
    ASSIGNED | ACCEPTED ──(customer or Operations)──► CANCELLED  (`cancelled`)
    EN_ROUTE | ARRIVED ──(Operations-confirmed)──► NO_SHOW      (`no_show`)

Cancelling, in the request's one transaction (any failure writes nothing):
- the job row is locked and re-checked; the move is the guarded
  `compare_and_set` with its event (customer actor, or the system with
  `requested_by` for Operations, as in Module 54 validation);
- the job records when, why, by whom, and the fee (0: no fee is approved,
  `policy.py`); the policy version and free window are filled in if the
  job was booked before they were frozen;
- a pending offer is withdrawn (`job_offers.status = cancelled`), so the
  worker's offer disappears and capacity frees; an accepted job keeps its
  worker (history) and becomes CANCELLED in the worker's list;
- an unpaid order is marked `cancelled`; a captured payment is refunded
  (amount paid − fee − already refunded) through the provider.
Cancelling an already-cancelled job returns it unchanged (idempotent).

No-show records the time only. It does NOT refund: what a missed visit
costs the customer is an Owner decision; Operations can refund manually
(`POST /operations/payments/{id}/refunds`)."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.instant_settings import service as instant_settings
from app.cancellations import policy
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM, ActorType, JobActor
from app.jobs.models import Job
from app.jobs.transitions import ALLOWED_FROM, compare_and_set
from app.offers.models import JobOffer, OfferStatus
from app.payments import service as payments
from app.payments.models import Payment, RefundReason, RequesterType
from app.payments.provider import PaymentProvider

CANCELLABLE: frozenset[JobStatus] = ALLOWED_FROM[JobStatus.CANCELLED]
NO_SHOW_FROM: frozenset[JobStatus] = ALLOWED_FROM[JobStatus.NO_SHOW]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite returns naive UTC


def blocked_reason(status: str) -> str | None:
    """Why a job can't be cancelled now (None: it can)."""
    current = JobStatus(status)
    if current in CANCELLABLE:
        return None
    if current == JobStatus.CANCELLED:
        return "already_cancelled"
    if current in (JobStatus.COMPLETED, JobStatus.NO_SHOW):
        return "finished"
    return "service_started"


@dataclass(frozen=True)
class CancellationTerms:
    cancellable: bool
    blocked_reason: str | None
    free_until: datetime
    late: bool
    fee_active: bool
    fee_minor: int
    paid_minor: int
    refund_minor: int
    currency: str | None


def terms(db: Session, job: Job, now: datetime) -> CancellationTerms:
    """What cancelling now would mean, read-only (the preview). The
    customer's view: `late` is past the free window."""
    payment = payments.payment_for_job(db, job.id)
    free_until = _aware(job.cancel_free_until) if job.cancel_free_until else policy.free_until(_aware(job.scheduled_at))
    late = now > free_until
    paid = payments.refundable_minor(payment) if payment is not None else 0
    fee = min(policy.fee_minor(late, paid), paid)
    reason = blocked_reason(job.status)
    return CancellationTerms(cancellable=reason is None, blocked_reason=reason, free_until=free_until, late=late,
                             fee_active=policy.FEE_ACTIVE, fee_minor=fee, paid_minor=paid, refund_minor=paid - fee,
                             currency=payment.currency if payment is not None else job.price_currency)


def _lock(db: Session, job_id: str) -> Job:
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update(of=Job)
                    .execution_options(populate_existing=True))
    if job is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.")
    return job


def cancel_job(db: Session, job_id: str, *, by: RequesterType, by_id: str, reason: str, now: datetime,
               provider: PaymentProvider | None) -> Job:
    job = _lock(db, job_id)
    if job.status == JobStatus.CANCELLED.value:
        return job  # idempotent
    blocked = blocked_reason(job.status)
    if blocked is not None:
        raise ApiError(ErrorCode.CONFLICT, "This booking can no longer be cancelled.",
                       details={"current_status": job.status, "reason": blocked})
    current = JobStatus(job.status)
    stated = terms(db, job, now)
    late = stated.late and by == RequesterType.CUSTOMER  # an Operations cancellation is never the customer's late one
    fee = stated.fee_minor if by == RequesterType.CUSTOMER else 0
    payment = payments.payment_for_job(db, job.id)
    refund_minor = payments.refundable_minor(payment) - fee if payment is not None else 0
    if refund_minor > 0 and provider is None:
        raise ApiError(ErrorCode.UNAVAILABLE, payments.PROVIDER_UNAVAILABLE)

    extra: dict[str, object] = {
        "cancelled_at": now, "cancellation_reason": reason, "cancelled_by_type": by.value,
        "cancellation_fee_minor": fee,
    }
    if job.cancellation_policy_version is None:
        extra.update(cancellation_policy_version=policy.POLICY_VERSION, cancel_free_until=stated.free_until)
    metadata: dict[str, object] = {"reason": reason, "late": late, "fee_minor": fee, "refund_minor": max(refund_minor, 0)}
    if by == RequesterType.OPERATIONS:
        metadata["requested_by"] = by_id
    actor = JobActor(ActorType.CUSTOMER, by_id) if by == RequesterType.CUSTOMER else SYSTEM
    compare_and_set(db, job, expected=current, target=JobStatus.CANCELLED, now=now, actor=actor, extra=extra,
                    metadata=metadata, conflict_message="This booking was changed by another request. Please refresh.")
    db.execute(update(JobOffer).where(JobOffer.job_id == job.id, JobOffer.status == OfferStatus.PENDING.value)
               .values(status=OfferStatus.CANCELLED.value, updated_at=now)
               .execution_options(synchronize_session=False))
    if payment is not None:
        payments.cancel_unpaid(db, job.id, now)
        if refund_minor > 0 and provider is not None:
            payments.create_refund(db, payment.id, refund_minor, RefundReason.CANCELLATION, by,
                                   by_id, None, provider, now)
    db.refresh(job)
    return job


def mark_no_show(db: Session, job_id: str, operator_id: str, now: datetime) -> Job:
    job = _lock(db, job_id)
    current = JobStatus(job.status)
    if current not in NO_SHOW_FROM:
        raise ApiError(ErrorCode.CONFLICT, "Only a visit that is on the way or on site can be marked as missed.",
                       details={"current_status": job.status})
    return compare_and_set(db, job, expected=current, target=JobStatus.NO_SHOW, now=now, actor=SYSTEM,
                           extra={"no_show_at": now}, metadata={"requested_by": operator_id},
                           conflict_message="This job was changed by another request. Please refresh.")


def payment_of(db: Session, job: Job) -> Payment | None:
    return payments.payment_for_job(db, job.id)


# --- T-M3: the MVP cancellation and refund rules (Sprint Pack section 1, contract E-91/E-92, D6) -------------------------
#
# Applied while INSTANT_GATES_ENFORCED (the earlier `cancel_job` above is unchanged for everything else). All amounts and the
# reason lists are TEST values the owner confirms later.
#
# Customer (E-91)                                   refund
#   before assignment                               automatic, FULL (what was captured)
#   assigned / accepted (before travel)             automatic, FULL
#   en_route .. scope_confirmed (travel started)    automatic, captured MINUS the provisional call-out fee (never below 0)
#   in_progress onward                              refused: 409 `cancel_not_allowed_use_support` (a support case, E-124)
# Staff (E-92)
#   `no_partner_assigned`, before assignment        automatic, FULL
#   partner/platform FAULT before travel starts     automatic, FULL        (statuses up to `accepted`)
#   partner/platform FAULT from `en_route` onward   NOT automatic: staff review and a two-person refund request (E-95)
#   any other code, before assignment               automatic, FULL
#   any other code, after assignment                NOT automatic: a two-person refund request (E-95)

PRE_ASSIGNMENT = frozenset({JobStatus.PAYMENT_PENDING, JobStatus.REQUESTED, JobStatus.VALIDATED,
                            JobStatus.READY_FOR_DISPATCH, JobStatus.OFFERED})
ASSIGNED_BEFORE_TRAVEL = frozenset({JobStatus.ASSIGNED, JobStatus.ACCEPTED})
TRAVELLING = frozenset({JobStatus.EN_ROUTE, JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED})
IN_WORK = frozenset({JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED, JobStatus.EVIDENCE_SUBMITTED})
AFTER_ARRIVAL = frozenset({JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED})
CUSTOMER_CAN_CANCEL = PRE_ASSIGNMENT | ASSIGNED_BEFORE_TRAVEL | TRAVELLING
STAFF_CAN_CANCEL = CUSTOMER_CAN_CANCEL | IN_WORK


@dataclass(frozen=True)
class MvpTerms:
    allowed: bool
    blocked_reason: str | None
    refund_minor: int
    call_out_fee_minor: int
    refund_path: str  # automatic | support | staff_review
    paid_minor: int
    currency: str | None


def _captured_orders(db: Session, job_id: str) -> list[Payment]:
    """The job's payments that hold money, in the order refunds are taken: extra, balance, then the advance last."""
    order = {"extra": 0, "balance": 1, "advance": 2}
    held = [p for p in payments.job_payments_by_kind(db, job_id) if payments.refundable_minor(p) > 0]
    return sorted(held, key=lambda p: (order.get(p.kind, 9), -p.sequence))


def terms_mvp(db: Session, job: Job, by: RequesterType, reason: str | None, call_out_fee_minor: int) -> MvpTerms:
    """What cancelling this job now would mean under the MVP rules (read-only)."""
    status = JobStatus(job.status)
    held = _captured_orders(db, job.id)
    paid = sum(payments.refundable_minor(p) for p in held)
    currency = held[0].currency if held else job.price_currency
    if status == JobStatus.CANCELLED:
        return MvpTerms(False, "already_cancelled", 0, 0, "automatic", paid, currency)
    if by == RequesterType.CUSTOMER:
        if status in IN_WORK:
            return MvpTerms(False, "cancel_not_allowed_use_support", 0, 0, "support", paid, currency)
        if status not in CUSTOMER_CAN_CANCEL:
            return MvpTerms(False, "finished", 0, 0, "automatic", paid, currency)
        # Owner rule (24 Dec 2026), until the client gives charges: no cancellation fee. Before the professional arrives
        # everything paid is refunded (the call-out fee is not charged); once they have arrived the advance is kept.
        fee = sum(payments.refundable_minor(p) for p in held if p.kind == "advance") if status in AFTER_ARRIVAL else 0
        deduction = instant_settings.stored(db)[0].rules.cancellation_deduction_bps
        if deduction is not None:  # an admin-set 10-30% replaces the rule above, from any stage before cleaning
            fee = paid * deduction // 10_000
        return MvpTerms(True, None, paid - fee, fee, "automatic", paid, currency)
    if status not in STAFF_CAN_CANCEL:
        return MvpTerms(False, "finished", 0, 0, "staff_review", paid, currency)
    before_assignment = status in PRE_ASSIGNMENT
    before_travel = before_assignment or status in ASSIGNED_BEFORE_TRAVEL
    if reason in policy.FAULT_REASONS:
        automatic = before_travel
    else:
        automatic = before_assignment
    return MvpTerms(True, None, paid if automatic else 0, 0, "automatic" if automatic else "staff_review", paid,
                    currency)


def cancel_job_mvp(db: Session, job_id: str, *, by: RequesterType, by_id: str, reason: str, note: str | None,
                   now: datetime, provider: PaymentProvider | None, call_out_fee_minor: int) -> tuple[Job, MvpTerms]:
    """Cancel under the MVP rules; refunds are created inside the request's one transaction, so a refund the provider
    refuses (503) cancels nothing. Repeating a cancel returns the cancelled job (idempotent)."""
    job = _lock(db, job_id)
    if job.status == JobStatus.CANCELLED.value:
        return job, terms_mvp(db, job, by, reason, call_out_fee_minor)
    stated = terms_mvp(db, job, by, reason, call_out_fee_minor)
    if not stated.allowed:
        raise ApiError(ErrorCode.CONFLICT, "This booking can no longer be cancelled here.",
                       details={"reason": stated.blocked_reason, "current_status": job.status})
    if stated.refund_minor > 0 and provider is None:
        raise ApiError(ErrorCode.UNAVAILABLE, payments.PROVIDER_UNAVAILABLE)
    current = JobStatus(job.status)
    extra: dict[str, object] = {
        "cancelled_at": now, "cancellation_reason": reason, "cancelled_by_type": by.value,
        "cancellation_fee_minor": stated.call_out_fee_minor,
        "cancellation_policy_version": policy.MVP_POLICY_VERSION,
    }
    metadata: dict[str, object] = {
        "reason": reason, "note": (note or "").strip() or None, "fee_minor": stated.call_out_fee_minor,
        "refund_minor": stated.refund_minor, "refund_path": stated.refund_path, "from_status": current.value,
        "fee_table_version": policy.FEE_TABLE_VERSION if stated.call_out_fee_minor else None}
    if by == RequesterType.OPERATIONS:
        metadata["requested_by"] = by_id
    actor = JobActor(ActorType.CUSTOMER, by_id) if by == RequesterType.CUSTOMER else JobActor(ActorType.SYSTEM, by_id)
    compare_and_set(db, job, expected=current, target=JobStatus.CANCELLED, now=now, actor=actor, extra=extra,
                    metadata={k: v for k, v in metadata.items() if v is not None},
                    conflict_message="This booking was changed by another request. Please refresh.")
    db.execute(update(JobOffer).where(JobOffer.job_id == job.id, JobOffer.status == OfferStatus.PENDING.value)
               .values(status=OfferStatus.CANCELLED.value, updated_at=now)
               .execution_options(synchronize_session=False))
    for unpaid in payments.job_payments_by_kind(db, job.id):  # an order still awaiting payment can never be paid now
        payments.cancel_order_if_unpaid(db, unpaid.id, now)
    remaining = stated.refund_minor
    for held in _captured_orders(db, job.id):
        if remaining <= 0 or provider is None:
            break
        take = min(remaining, payments.refundable_minor(held))
        payments.create_refund(db, held.id, take, RefundReason.CANCELLATION, by, by_id, None, provider, now)
        remaining -= take
    db.refresh(job)
    return job, stated
