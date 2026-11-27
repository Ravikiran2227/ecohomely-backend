"""T-M3 (contract E-95/E-96, X4): the two-person refund request. A request pays NOTHING; the approval of a DIFFERENT person
makes the server refund through the provider, under the payment lock, once. A refused or failed approval writes nothing."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.payments import service as payments
from app.payments.models import RefundReason, RequesterType
from app.payments.provider import PaymentProvider
from app.refunds.models import RefundRequest, RequestState


def pending_total(db: Session, payment_id: str) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(RefundRequest.amount_minor), 0)).where(
        RefundRequest.payment_id == payment_id, RefundRequest.state == RequestState.PENDING.value)) or 0)


def create_request(db: Session, payment_id: str, amount_minor: int, reason: RefundReason, note: str | None,
                   actor_id: str, role: str, now: datetime) -> RefundRequest:
    payment = payments.load_payment(db, payment_id)
    if payment.status not in payments.CAPTURED_STATES:
        raise ApiError(ErrorCode.CONFLICT, "Only a captured payment can be refunded.",
                       details={"reason": "payment_not_captured", "payment_status": payment.status})
    available = payments.refundable_minor(payment) - pending_total(db, payment.id)
    if amount_minor > available:
        raise ApiError(ErrorCode.CONFLICT, "The request exceeds what can still be refunded.",
                       details={"reason": "refund_exceeds_refundable", "refundable_minor": max(available, 0)})
    request = RefundRequest(id=f"rr-{uuid4().hex}", payment_id=payment.id, job_id=payment.job_id,
                            amount_minor=amount_minor, reason=reason.value, note=(note or "").strip() or None,
                            state=RequestState.PENDING.value, requested_by=actor_id, requested_role=role,
                            requested_at=now)
    db.add(request)
    db.flush()
    return request


def load(db: Session, request_id: str, *, lock: bool = False) -> RefundRequest:
    query = select(RefundRequest).where(RefundRequest.id == request_id)
    row = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Refund request not found.", details={"reason": "approval_unknown"})
    return row


def decide(db: Session, request_id: str, *, approve: bool, actor_id: str, note: str | None, now: datetime,
           provider: PaymentProvider | None) -> RefundRequest:
    request = load(db, request_id, lock=True)
    if request.state != RequestState.PENDING.value:
        raise ApiError(ErrorCode.CONFLICT, "This request was already decided.",
                       details={"reason": "already_decided", "state": request.state})
    if request.requested_by == actor_id:
        raise ApiError(ErrorCode.CONFLICT, "A different person must decide a refund request.",
                       details={"reason": "separation_of_duties"})
    if not approve and not (note or "").strip():
        raise ApiError(ErrorCode.VALIDATION, "A reason is required to reject.", details={"reason": "note_required"})
    if approve:
        if provider is None:
            raise ApiError(ErrorCode.UNAVAILABLE, payments.PROVIDER_UNAVAILABLE)
        refund = payments.create_refund(db, request.payment_id, request.amount_minor, RefundReason(request.reason),
                                        RequesterType.OPERATIONS, actor_id, f"rr-{request.id}", provider, now)
        request.refund_id = refund.id
    request.state = RequestState.APPROVED.value if approve else RequestState.REJECTED.value
    request.decided_by, request.decided_at, request.decision_note = actor_id, now, (note or "").strip() or None
    db.flush()
    return request
