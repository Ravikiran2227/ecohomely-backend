"""S1-T4 (PROPOSED contract R1 section 4): ToLet payment and moderation rules. Decided defaults: DECISIONS T-102..

Money:
- Plans come from config (TOLET_* settings; the existing live values, PROVISIONAL). The order amount and duration are the
  server's at order time; a request never carries an amount (422 `amount_not_allowed`).
- Ownership: the Cloud Function checks that the caller owns the listing in Firestore and sends `owner_uid`; 05 also
  refuses an order when it already knows the listing under another owner (409 `listing_not_owned`).
- Reserve-first: an open (created, unexpired) order of the same listing, owner and plan is answered again.
- One capture per order (compare-and-set + unique payment id). A capture the provider confirms after the order expired
  still activates (the money was taken). `active_until` = max(now, current active_until) + the plan's days.
- A listing hidden by moderation cannot be paid for (409 `listing_hidden`). ToLet refunds: E-95 `kind: tolet` (OPEN, not
  built here).

Moderation: one person with a reason (AS-16), audited; `hide` / `restore` change the state and write an outbox event;
`keep` closes the open review items without a change.

Outbox: `tolet.payment_captured`, `tolet.expired`, `tolet.moderation_changed`; Functions pull them in `seq` order."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.core.errors import ApiError, ErrorCode
from app.payments.provider import PaymentProvider, PaymentProviderError, ProviderPayment
from app.tolet.models import (
    PLAN_CODES, ModerationState, ReviewStatus, ToletEvent, ToletListingState, ToletOrder, ToletOrderStatus,
    ToletReviewItem,
)

CURRENCY = "INR"
CONTACT_LIKE = re.compile(r"(\d[\s-]?){10,}|@")  # a phone number or an e-mail inside owner text


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def iso(value: datetime | None) -> str | None:
    return _aware(value).astimezone(UTC).isoformat() if value is not None else None


@dataclass(frozen=True)
class Plan:
    plan_code: str
    price_minor: int
    duration_days: int
    photo_limit: int | None


def plans(settings: Any) -> list[Plan]:
    return [Plan(code, int(getattr(settings, f"tolet_{code}_price_minor")), int(getattr(settings, f"tolet_{code}_days")),
                 getattr(settings, f"tolet_{code}_photo_limit")) for code in PLAN_CODES]


def plan_for(settings: Any, code: str) -> Plan:
    for plan in plans(settings):
        if plan.plan_code == code:
            return plan
    raise ApiError(ErrorCode.VALIDATION, "Unknown plan.", details={"reason": "plan_unknown"})


def _emit(db: Session, kind: str, listing_id: str, now: datetime, payload: dict[str, Any]) -> None:
    db.add(ToletEvent(event_type=kind, listing_id=listing_id, payload=json.dumps(payload, sort_keys=True),
                      created_at=now))
    db.flush()


def _state(db: Session, listing_id: str) -> ToletListingState | None:
    return db.get(ToletListingState, listing_id)


def _ensure_state(db: Session, listing_id: str, owner_uid: str, now: datetime) -> ToletListingState:
    state = _state(db, listing_id)
    if state is None:
        state = ToletListingState(listing_id=listing_id, owner_uid=owner_uid,
                                  moderation_state=ModerationState.VISIBLE.value, created_at=now, updated_at=now)
        db.add(state)
        db.flush()
    return state


# --- orders (E-151) ---------------------------------------------------------------------------------------------


def create_order(db: Session, provider: PaymentProvider, *, listing_id: str, owner_uid: str, plan_code: str,
                 now: datetime, settings: Any) -> ToletOrder:
    plan = plan_for(settings, plan_code)
    state = _state(db, listing_id)
    if state is not None and state.owner_uid != owner_uid:
        raise ApiError(ErrorCode.CONFLICT, "This listing belongs to someone else.",
                       details={"reason": "listing_not_owned"})
    if state is not None and state.moderation_state == ModerationState.HIDDEN.value:
        raise ApiError(ErrorCode.CONFLICT, "This listing is hidden by moderation.", details={"reason": "listing_hidden"})
    for order in db.scalars(select(ToletOrder).where(
            ToletOrder.listing_id == listing_id, ToletOrder.owner_uid == owner_uid, ToletOrder.plan_code == plan_code,
            ToletOrder.status == ToletOrderStatus.CREATED.value).order_by(ToletOrder.created_at.desc())):
        if _aware(order.expires_at) > _aware(now):
            return order  # reserve-first: one open order, one charge
    order_id = f"tord-{uuid4().hex[:20]}"
    try:
        provider_order = provider.create_order(plan.price_minor, CURRENCY, order_id,
                                               notes={"kind": "tolet", "order": order_id, "plan": plan_code})
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    order = ToletOrder(id=order_id, listing_id=listing_id, owner_uid=owner_uid, plan_code=plan_code,
                       amount_minor=plan.price_minor, currency=CURRENCY, duration_days=plan.duration_days,
                       provider=provider.name, provider_order_id=provider_order.id,
                       status=ToletOrderStatus.CREATED.value,
                       expires_at=now + timedelta(minutes=settings.tolet_order_expiry_minutes), created_at=now,
                       updated_at=now)
    db.add(order)
    _ensure_state(db, listing_id, owner_uid, now)
    db.flush()
    audit(db, kind="tolet.order_created", actor="service:functions", subject=order.id, now=now, roles=("service",),
          after={"listing_id": listing_id, "plan_code": plan_code, "amount_minor": plan.price_minor})
    return order


# --- capture (E-152 and the webhook) ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Capture:
    order: ToletOrder
    outcome: str  # captured | duplicate | payment_mismatch | amount_mismatch | capture_pending | failed | order_expired


def _activate(db: Session, order: ToletOrder, now: datetime) -> datetime:
    state = _ensure_state(db, order.listing_id, order.owner_uid, now)
    start = _aware(now)
    if state.active_until is not None and _aware(state.active_until) > start:
        start = _aware(state.active_until)
    end = start + timedelta(days=order.duration_days)
    state.active_until, state.updated_at = end, now
    db.flush()
    return end


def capture(db: Session, order: ToletOrder, payment_id: str, now: datetime, source: str) -> Capture:
    if order.status == ToletOrderStatus.CAPTURED.value:
        return Capture(order, "duplicate" if order.provider_payment_id == payment_id else "payment_mismatch")
    try:
        with db.begin_nested():
            moved = db.execute(update(ToletOrder).where(
                ToletOrder.id == order.id,
                ToletOrder.status.in_([ToletOrderStatus.CREATED.value, ToletOrderStatus.EXPIRED.value]))
                .values(status=ToletOrderStatus.CAPTURED.value, provider_payment_id=payment_id, captured_at=now,
                        updated_at=now).execution_options(synchronize_session=False)).rowcount  # type: ignore
    except IntegrityError:  # this payment id already captured another order
        return Capture(order, "payment_mismatch")
    db.refresh(order)
    if moved != 1:
        return Capture(order, "duplicate" if order.provider_payment_id == payment_id else "payment_mismatch")
    end = _activate(db, order, now)
    order.active_until = end
    db.flush()
    _emit(db, "tolet.payment_captured", order.listing_id, now, {
        "listing_id": order.listing_id, "owner_uid": order.owner_uid, "order_id": order.id,
        "plan_code": order.plan_code, "active_until": iso(end)})
    audit(db, kind="tolet.captured", actor="system", subject=order.id, now=now, roles=(),
          after={"source": source, "listing_id": order.listing_id, "active_until": iso(end)})
    return Capture(order, "captured")


def _reported(db: Session, order: ToletOrder, reported: ProviderPayment, now: datetime, source: str) -> Capture:
    if reported.order_id is not None and reported.order_id != order.provider_order_id:
        return Capture(order, "payment_mismatch")
    if reported.amount_minor is not None and (reported.amount_minor != order.amount_minor
                                              or (reported.currency or order.currency) != order.currency):
        return Capture(order, "amount_mismatch")
    if reported.captured:
        return capture(db, order, reported.id, now, source)
    if order.status == ToletOrderStatus.EXPIRED.value or _aware(order.expires_at) <= _aware(now):
        return Capture(order, "order_expired")
    return Capture(order, "failed" if reported.status == "failed" else "capture_pending")


def verify(db: Session, provider: PaymentProvider, *, owner_uid: str, order_id: str, provider_order_id: str,
           provider_payment_id: str, signature: str, now: datetime) -> Capture:
    order = db.get(ToletOrder, order_id)
    if order is None or order.owner_uid != owner_uid:
        raise ApiError(ErrorCode.NOT_FOUND, "Order not found.", details={"reason": "order_not_found"})
    if provider_order_id != order.provider_order_id or not provider.verify_payment_signature(
            order.provider_order_id, provider_payment_id, signature):
        audit(db, kind="tolet.signature_invalid", actor=f"customer:{owner_uid}"[:128], subject=order.id, now=now,
              roles=("customer",), after={"payment_id": provider_payment_id})
        db.commit()  # keep the audit record of the refused attempt
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
            "loc": ["body", "signature"], "msg": "The payment signature is not valid.", "type": "signature_invalid"}])
    if order.status == ToletOrderStatus.CAPTURED.value:
        return capture(db, order, provider_payment_id, now, "client")
    try:
        reported = provider.fetch_payment(provider_payment_id)
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    return _reported(db, order, reported, now, "client")


def capture_from_webhook(db: Session, *, provider_order_id: str | None, payment_id: str | None, amount: Any,
                         currency: Any, failed: bool, now: datetime) -> str | None:
    """Called by the payment webhook for an order that is neither a job payment nor a subscription order. None: not a
    ToLet order either. The webhook signature was already checked by the caller."""
    if not provider_order_id or not payment_id:
        return None
    order = db.scalar(select(ToletOrder).where(ToletOrder.provider_order_id == provider_order_id))
    if order is None:
        return None
    if failed:
        audit(db, kind="tolet.payment_failed", actor="system", subject=order.id, now=now, roles=(),
              after={"payment_id": payment_id})
        return "processed"
    reported = ProviderPayment(id=payment_id, status="captured", order_id=provider_order_id,
                               amount_minor=amount if isinstance(amount, int) and not isinstance(amount, bool) else -1,
                               currency=currency if isinstance(currency, str) else None)
    _reported(db, order, reported, now, "webhook")
    return "processed"


# --- review items and moderation (E-154 .. E-156) ---------------------------------------------------------------


def _clean(value: str, field: str) -> str:
    text = " ".join(value.split())
    if CONTACT_LIKE.search(text):
        raise ApiError(ErrorCode.VALIDATION, "No phone number or e-mail in listing text.",
                       details={"reason": "contact_in_text", "field": field})
    return text


def add_review_item(db: Session, *, listing_id: str, owner_uid: str, title: str, area_label: str, pincode: str | None,
                    photo_count: int, plan_code: str | None, event: str, now: datetime) -> ToletReviewItem:
    state = _state(db, listing_id)
    if state is not None and state.owner_uid != owner_uid:
        raise ApiError(ErrorCode.CONFLICT, "This listing belongs to someone else.",
                       details={"reason": "listing_not_owned"})
    row = ToletReviewItem(id=f"tri-{uuid4().hex[:16]}", listing_id=listing_id, owner_uid=owner_uid,
                          title=_clean(title, "title"), area_label=_clean(area_label, "area_label"), pincode=pincode,
                          photo_count=photo_count, plan_code=plan_code, event=event,
                          status=ReviewStatus.OPEN.value, created_at=now)
    db.add(row)
    _ensure_state(db, listing_id, owner_uid, now)
    db.flush()
    return row


def moderate(db: Session, *, listing_id: str, action: str, reason_code: str, note: str | None, actor: str,
             roles: tuple[str, ...], department: str | None, now: datetime) -> tuple[ToletListingState, bool]:
    """(state, changed). 404 `listing_unknown` when 05 has never seen the listing (no review item, no order)."""
    state = _state(db, listing_id)
    if state is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Listing not known.", details={"reason": "listing_unknown"})
    before = state.moderation_state
    target = {"hide": ModerationState.HIDDEN.value, "restore": ModerationState.VISIBLE.value}.get(action, before)
    changed = target != before
    if changed:
        state.moderation_state, state.moderation_reason = target, reason_code
        state.moderated_by, state.moderated_at, state.updated_at = actor, now, now
        _emit(db, "tolet.moderation_changed", listing_id, now, {"listing_id": listing_id, "moderation_state": target})
    for item in db.scalars(select(ToletReviewItem).where(ToletReviewItem.listing_id == listing_id,
                                                         ToletReviewItem.status == ReviewStatus.OPEN.value)):
        item.status, item.decided_by, item.decided_at, item.decision = ReviewStatus.REVIEWED.value, actor, now, action
    db.flush()
    audit(db, kind="tolet.moderated", actor=actor, subject=listing_id, now=now, roles=roles, department=department,
          reason_code=reason_code, before={"moderation_state": before},
          after={"moderation_state": target, "action": action, "note": note})
    return state, changed


# --- the outbox and expiry --------------------------------------------------------------------------------------


def events_after(db: Session, after: int, limit: int) -> list[ToletEvent]:
    return list(db.scalars(select(ToletEvent).where(ToletEvent.seq > after).order_by(ToletEvent.seq).limit(limit)))


def expire(database: Any, now: datetime, limit: int = 500) -> dict[str, list[str]]:
    """Scheduler task `tolet_expiry`: one `tolet.expired` event per listing whose paid period ended (once per period);
    CREATED orders past their expiry -> EXPIRED."""
    result: dict[str, list[str]] = {"listings": [], "orders": []}
    with database.session_factory() as session, session.begin():
        for state in session.scalars(select(ToletListingState).where(
                ToletListingState.active_until.is_not(None), ToletListingState.active_until <= now,
                or_(ToletListingState.expiry_sent_for.is_(None),
                    ToletListingState.expiry_sent_for != ToletListingState.active_until))
                .order_by(ToletListingState.active_until).limit(limit)):
            state.expiry_sent_for, state.updated_at = state.active_until, now
            _emit(session, "tolet.expired", state.listing_id, now,
                  {"listing_id": state.listing_id, "active_until": iso(state.active_until)})
            result["listings"].append(state.listing_id)
        for order in session.scalars(select(ToletOrder).where(
                ToletOrder.status == ToletOrderStatus.CREATED.value, ToletOrder.expires_at <= now)
                .order_by(ToletOrder.expires_at).limit(limit)):
            order.status, order.updated_at = ToletOrderStatus.EXPIRED.value, now
            result["orders"].append(order.id)
    return result
