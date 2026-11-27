"""Stage 3 FIN-PAY-006 rules (contract section 16.2 with C8; T2-85..T2-87; DECISIONS T-164..).

- Orders (E-381a) come only from the Functions callable (service realm). The amount is the callable's server-read
  amount; 05 cross-checks it against the Regular read model when 05 knows the booking (`_payable`), and refuses what
  the read model proves wrong. One open order per booking (reserve-first: the open order is answered again while it
  lives; a different amount while one is open is refused). A new order only after the open one expired.
- Capture (E-381b verify, or the webhook, whichever first) is a compare-and-set on the order; the provider payment id is
  unique. A capture confirmed after the order expired still counts (the money was taken). Every capture writes ONE
  outbox event `regular.payment_captured`; a second captured order of the same booking is recorded and audited
  (`regular.second_capture`) and its event is emitted too: the Functions writer opens its `second_capture` item and
  ops refund (FIN-REF-001). 05 never writes Firestore."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.core.errors import ApiError, ErrorCode
from app.payments.provider import PaymentProvider, PaymentProviderError, ProviderPayment
from app.regular_pay.models import RegularOrderStatus as S
from app.regular_pay.models import RegularPaymentEvent, RegularPaymentOrder

CURRENCY = "INR"
SERVICE_ACTOR = "service:functions"
NOT_PAYABLE_STATUSES = ("cancelled", "expired", "rejected")


def aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def iso(value: datetime | None) -> str | None:
    return aware(value).astimezone(UTC).isoformat() if value is not None else None


def _refuse(reason: str, message: str, **extra: Any) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason, **extra})


def live_status(order: RegularPaymentOrder, now: datetime) -> str:
    if order.status == S.CREATED.value and aware(order.expires_at) <= aware(now):
        return S.EXPIRED.value  # computed from the clock; recorded when the next order is made
    return order.status


def _payable(db: Session, booking_id: str, customer_uid: str, amount_minor: int) -> None:
    """Defence in depth: refuse what the read model PROVES wrong (the callable already checked Firestore). Unknown
    booking or a snapshot not yet completed: the callable is the authority (events may lag)."""
    from app.regular_rm.models import RegularRmBooking

    row = db.get(RegularRmBooking, booking_id)
    if row is None:
        return
    if row.customer_uid and row.customer_uid != customer_uid:
        raise _refuse("booking_not_payable", "This booking belongs to someone else.", why="not_participant")
    if row.payment_status == "paid":
        raise _refuse("booking_not_payable", "This booking is already paid.", why="paid")
    if row.status in NOT_PAYABLE_STATUSES:
        raise _refuse("booking_not_payable", "This booking was not completed.", why="not_completed")
    if row.price_source != "server":
        raise _refuse("booking_not_payable", "A legacy-priced booking is not charged online.", why="not_server_priced")
    if row.additional_work_status in ("requested", "pending"):
        raise _refuse("booking_not_payable", "An extra-work request is unanswered.", why="additional_work_pending")
    if row.status == "completed":
        allowed = {v for v in (row.total_minor, row.amount_minor) if v}
        if allowed and amount_minor not in allowed:
            raise _refuse("booking_not_payable", "The amount does not match the booking.", why="amount_mismatch")


def create_order(db: Session, provider: PaymentProvider, *, booking_id: str, customer_uid: str, amount_minor: int,
                 now: datetime, expiry_minutes: int) -> tuple[RegularPaymentOrder, bool]:
    """(order, reused). 409 `already_captured`, `booking_not_payable` (`why`); 503 provider down."""
    captured = db.scalar(select(RegularPaymentOrder).where(RegularPaymentOrder.booking_id == booking_id,
                                                           RegularPaymentOrder.status == S.CAPTURED.value))
    if captured is not None:
        raise _refuse("already_captured", "This booking is already paid online.", order_id=captured.id)
    _payable(db, booking_id, customer_uid, amount_minor)
    open_order = db.scalar(select(RegularPaymentOrder).where(RegularPaymentOrder.booking_id == booking_id,
                                                             RegularPaymentOrder.status == S.CREATED.value)
                           .with_for_update())
    if open_order is not None:
        if aware(open_order.expires_at) > aware(now):
            if open_order.customer_uid != customer_uid or open_order.amount_minor != amount_minor:
                raise _refuse("booking_not_payable", "Another order of this booking is still open.", why="order_open",
                              expires_at=iso(open_order.expires_at))
            return open_order, True  # reserve-first: one open order, one charge
        open_order.status, open_order.updated_at = S.EXPIRED.value, now
        db.flush()
    order_id = f"rpo-{uuid4().hex[:20]}"
    try:
        provider_order = provider.create_order(amount_minor, CURRENCY, order_id,
                                               notes={"kind": "regular", "order": order_id, "booking": booking_id})
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    order = RegularPaymentOrder(id=order_id, booking_id=booking_id, customer_uid=customer_uid,
                                amount_minor=amount_minor, currency=CURRENCY, provider=provider.name,
                                provider_order_id=provider_order.id, status=S.CREATED.value,
                                expires_at=now + timedelta(minutes=expiry_minutes), created_at=now, updated_at=now)
    try:
        with db.begin_nested():
            db.add(order)
            db.flush()
    except IntegrityError:  # a parallel request opened the booking's order first
        raise _refuse("booking_not_payable", "Another order of this booking is being opened.", why="order_open") from None
    audit(db, kind="regular.order_created", actor=SERVICE_ACTOR, subject=order.id, now=now, roles=("service",),
          after={"booking_id": booking_id, "amount_minor": amount_minor})
    return order, False


@dataclass(frozen=True)
class Capture:
    order: RegularPaymentOrder
    outcome: str  # captured | duplicate | payment_mismatch | amount_mismatch | capture_pending | failed | order_expired


def capture(db: Session, order: RegularPaymentOrder, payment_id: str, now: datetime, source: str) -> Capture:
    if order.status == S.CAPTURED.value:
        return Capture(order, "duplicate" if order.provider_payment_id == payment_id else "payment_mismatch")
    try:
        with db.begin_nested():
            moved = db.execute(update(RegularPaymentOrder).where(
                RegularPaymentOrder.id == order.id,
                RegularPaymentOrder.status.in_([S.CREATED.value, S.EXPIRED.value, S.FAILED.value]))
                .values(status=S.CAPTURED.value, provider_payment_id=payment_id, captured_at=now,
                        capture_source=source, updated_at=now)
                .execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    except IntegrityError:  # this payment id already captured another order
        return Capture(order, "payment_mismatch")
    db.refresh(order)
    if moved != 1:
        return Capture(order, "duplicate" if order.provider_payment_id == payment_id else "payment_mismatch")
    others = db.scalar(select(RegularPaymentOrder.id).where(RegularPaymentOrder.booking_id == order.booking_id,
                                                            RegularPaymentOrder.status == S.CAPTURED.value,
                                                            RegularPaymentOrder.id != order.id))
    db.add(RegularPaymentEvent(event_type="regular.payment_captured", booking_id=order.booking_id, order_id=order.id,
                               amount_minor=order.amount_minor, captured_at=now, created_at=now))
    db.flush()
    audit(db, kind="regular.captured", actor="system", subject=order.id, now=now, roles=(),
          after={"source": source, "booking_id": order.booking_id, "amount_minor": order.amount_minor})
    if others is not None:
        audit(db, kind="regular.second_capture", actor="system", subject=order.id, now=now, roles=(),
              after={"booking_id": order.booking_id, "first_order": others, "refund": "FIN-REF-001"})
    return Capture(order, "captured")


def _reported(db: Session, order: RegularPaymentOrder, reported: ProviderPayment, now: datetime,
              source: str) -> Capture:
    if reported.order_id is not None and reported.order_id != order.provider_order_id:
        return Capture(order, "payment_mismatch")
    if reported.amount_minor is not None and (reported.amount_minor != order.amount_minor
                                              or (reported.currency or order.currency) != order.currency):
        audit(db, kind="regular.amount_mismatch", actor="system", subject=order.id, now=now, roles=(),
              after={"source": source, "reported_minor": reported.amount_minor})
        return Capture(order, "amount_mismatch")
    if reported.captured:
        return capture(db, order, reported.id, now, source)
    if live_status(order, now) == S.EXPIRED.value:
        return Capture(order, "order_expired")
    return Capture(order, "failed" if reported.status == "failed" else "capture_pending")


def verify(db: Session, provider: PaymentProvider, *, customer_uid: str, order_id: str, provider_order_id: str,
           provider_payment_id: str, signature: str, now: datetime) -> Capture:
    order = db.get(RegularPaymentOrder, order_id)
    if order is None or order.customer_uid != customer_uid:
        raise ApiError(ErrorCode.NOT_FOUND, "Order not found.", details={"reason": "order_not_found"})
    if provider_order_id != order.provider_order_id or not provider.verify_payment_signature(
            order.provider_order_id, provider_payment_id, signature):
        audit(db, kind="regular.signature_invalid", actor=f"customer:{customer_uid}"[:128], subject=order.id, now=now,
              roles=("customer",), after={"payment_id": provider_payment_id[:64]})
        db.commit()  # keep the audit record of the refused attempt
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
            "loc": ["body", "signature"], "msg": "The payment signature is not valid.", "type": "signature_invalid"}])
    if order.status == S.CAPTURED.value:
        return capture(db, order, provider_payment_id, now, "client")
    try:
        reported = provider.fetch_payment(provider_payment_id)
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    return _reported(db, order, reported, now, "client")


def capture_from_webhook(db: Session, *, provider_order_id: str | None, payment_id: str | None, amount: Any,
                         currency: Any, failed: bool, now: datetime) -> str | None:
    """Called by the payment webhook for an order that is not a job payment. None: not a Regular order. The webhook
    signature was already checked by the caller."""
    if not provider_order_id or not payment_id:
        return None
    order = db.scalar(select(RegularPaymentOrder).where(RegularPaymentOrder.provider_order_id == provider_order_id))
    if order is None:
        return None
    if failed:
        audit(db, kind="regular.payment_failed", actor="system", subject=order.id, now=now, roles=(),
              after={"payment_id": payment_id})
        return "processed"
    reported = ProviderPayment(id=payment_id, status="captured", order_id=provider_order_id,
                               amount_minor=amount if isinstance(amount, int) and not isinstance(amount, bool) else -1,
                               currency=currency if isinstance(currency, str) else None)
    _reported(db, order, reported, now, "webhook")
    return "processed"


def events_after(db: Session, after: int, limit: int) -> list[RegularPaymentEvent]:
    return list(db.scalars(select(RegularPaymentEvent).where(RegularPaymentEvent.seq > after)
                           .order_by(RegularPaymentEvent.seq).limit(limit)))
