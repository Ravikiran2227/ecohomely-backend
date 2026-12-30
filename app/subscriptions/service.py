"""S1-T3 (PROPOSED contract R1 section 3; FIN-SUB-001): partner subscription orders, verification and expiry.

Money rules (decided, DECISIONS T-92..):
- The amount is ALWAYS the server's configured plan price at order time (SUBSCRIPTION_PRICE_SOLO_MINOR /
  SUBSCRIPTION_PRICE_TEAM_MINOR, PROVISIONAL test values; owner input). The request carries only `plan`.
- The plan must match what the partner declared (`team` only for a team partner, `solo` otherwise: 422
  `plan_not_allowed`); a team MEMBER cannot buy (403 `team_owner_only`: the team's plan is the owner's).
- An open (created, unexpired) order of the same partner and plan is answered again instead of creating a second
  provider order (reserve-first; one order, one charge).
- Renewal opens SUBSCRIPTION_RENEWAL_WINDOW_DAYS before the period end (409 `renewal_not_open` earlier); the new period
  runs from max(now, current period end) for SUBSCRIPTION_PERIOD_DAYS.
- Verify: the checkout signature (constant time), then the provider's own record (server to server); captured ->
  the order is captured ONCE (compare-and-set + unique payment id) and the subscription activated. A capture that
  arrives after the order expired still activates (the money was taken; there is no refund route, OPEN).
- No grace: the `subscription_expiry` task marks `expired` at the period end; expiry blocks only NEW Instant offers.
- Subscription refunds: OPEN (owner + legal); no route."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.core.errors import ApiError, ErrorCode
from app.gates.models import SubscriptionPlan, SubscriptionStatus, WorkerSubscription
from app.gates.service import effective_subscription, subscription_for, subscription_state, worker_for
from app.payments.provider import PaymentProvider, PaymentProviderError, ProviderPayment
from app.subscriptions.models import OrderStatus, SubscriptionOrder
from app.teams.service import owner_only, partner_type_of, team_owner_subject

CURRENCY = "INR"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return _aware(value).astimezone(UTC).isoformat() if value is not None else None


def price_for(settings: Any, plan: str) -> int:
    return int(settings.subscription_price_team_minor if plan == SubscriptionPlan.TEAM.value
               else settings.subscription_price_solo_minor)


def _event(db: Session, kind: str, actor: str, subject: str, now: datetime, after: dict[str, Any]) -> None:
    audit(db, kind=kind, actor=actor, subject=subject, now=now, roles=("partner",) if actor != "system" else (),
          after=after)


# --- E-146 ------------------------------------------------------------------------------------------------------


def view(db: Session, subject: str, now: datetime, settings: Any) -> dict[str, Any]:
    """E-146 (+ CR-A11e `payer`). A member reads the team's state (the owner's `team` plan); `payer` says who pays.
    `expires_at` stays for earlier clients (= `period_end`)."""
    owner = team_owner_subject(db, subject)
    sub = effective_subscription(db, subject)
    plan = sub.plan if sub is not None else (
        SubscriptionPlan.TEAM.value if owner is not None or partner_type_of(db, subject) == "team"
        else SubscriptionPlan.SOLO.value)
    period_end = sub.expires_at if sub is not None and sub.status != SubscriptionStatus.TRIAL.value else None
    renewable_from = (_aware(period_end) - timedelta(days=settings.subscription_renewal_window_days)
                      if period_end is not None else None)
    return {"plan": plan, "status": subscription_state(sub, now),
            "trial_ends_at": _iso(sub.trial_ends_at) if sub else None,
            "period_start": _iso(sub.period_start) if sub else None, "period_end": _iso(period_end),
            "expires_at": _iso(sub.expires_at) if sub else None,
            "price_minor": price_for(settings, plan), "currency": CURRENCY,
            "renewable_from": _iso(renewable_from), "payer": "team_owner" if owner is not None else "self"}


# --- E-147 ------------------------------------------------------------------------------------------------------


def _open_order(db: Session, subject: str, plan: str, provider_name: str, now: datetime) -> SubscriptionOrder | None:
    for order in db.scalars(select(SubscriptionOrder).where(
            SubscriptionOrder.auth_subject == subject, SubscriptionOrder.plan == plan,
            SubscriptionOrder.provider == provider_name,  # an order of another provider cannot be paid here
            SubscriptionOrder.status == OrderStatus.CREATED.value).order_by(SubscriptionOrder.created_at.desc())):
        if _aware(order.expires_at) > _aware(now):
            return order
    return None


def create_order(db: Session, provider: PaymentProvider, *, subject: str, plan: str, now: datetime,
                 settings: Any) -> SubscriptionOrder:
    if team_owner_subject(db, subject) is not None:
        raise owner_only()
    declared = partner_type_of(db, subject)
    if (plan == SubscriptionPlan.TEAM.value) != (declared == "team"):
        raise ApiError(ErrorCode.VALIDATION, "This plan does not match your partner type.",
                       details={"reason": "plan_not_allowed", "partner_type": declared})
    current = subscription_for(db, subject)
    if (current is not None and current.status == SubscriptionStatus.ACTIVE.value and current.expires_at is not None
            and _aware(current.expires_at) - timedelta(days=settings.subscription_renewal_window_days) > _aware(now)):
        raise ApiError(ErrorCode.CONFLICT, "Renewal is not open yet.", details={
            "reason": "renewal_not_open",
            "renewable_from": _iso(_aware(current.expires_at)
                                   - timedelta(days=settings.subscription_renewal_window_days))})
    existing = _open_order(db, subject, plan, provider.name, now)
    if existing is not None:
        return existing
    order_id = f"sord-{uuid4().hex[:20]}"
    amount = price_for(settings, plan)
    try:
        provider_order = provider.create_order(amount, CURRENCY, order_id,
                                               notes={"kind": "subscription", "order": order_id, "plan": plan})
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    order = SubscriptionOrder(id=order_id, auth_subject=subject, plan=plan, amount_minor=amount, currency=CURRENCY,
                              provider=provider.name, provider_order_id=provider_order.id,
                              status=OrderStatus.CREATED.value,
                              expires_at=now + timedelta(minutes=settings.subscription_order_expiry_minutes),
                              created_at=now, updated_at=now)
    db.add(order)
    db.flush()
    _event(db, "subscription.order_created", subject, order.id, now, {"plan": plan, "amount_minor": amount})
    return order


def is_past(value: datetime, now: datetime) -> bool:
    return _aware(value) <= _aware(now)


# --- E-148 and the webhook --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Verification:
    order: SubscriptionOrder
    outcome: str  # captured | duplicate | capture_pending | failed


def _activate(db: Session, order: SubscriptionOrder, now: datetime, settings: Any) -> datetime:
    sub = subscription_for(db, order.auth_subject)
    start = _aware(now)
    if (sub is not None and sub.status == SubscriptionStatus.ACTIVE.value and sub.expires_at is not None
            and _aware(sub.expires_at) > start):
        start = _aware(sub.expires_at)
    end = start + timedelta(days=settings.subscription_period_days)
    if sub is None:
        worker = worker_for(db, order.auth_subject)
        sub = WorkerSubscription(id=f"sub-{uuid4().hex}", auth_subject=order.auth_subject,
                                 worker_id=worker.id if worker else None, plan=order.plan,
                                 status=SubscriptionStatus.ACTIVE.value, created_at=now, updated_at=now)
        db.add(sub)
    if sub.period_start is None or sub.status != SubscriptionStatus.ACTIVE.value or _aware(sub.expires_at) <= _aware(now):
        sub.period_start = now  # a new paid period (a renewal keeps the running period's start)
    sub.plan, sub.status, sub.expires_at, sub.updated_at = order.plan, SubscriptionStatus.ACTIVE.value, end, now
    db.flush()
    return end


def capture(db: Session, order: SubscriptionOrder, payment_id: str, now: datetime, settings: Any,
            source: str) -> Verification:
    """The ONE capture of an order (compare-and-set created/expired -> captured; the payment id is unique)."""
    if order.status == OrderStatus.CAPTURED.value:
        return Verification(order, "duplicate" if order.provider_payment_id == payment_id else "payment_mismatch")
    try:
        with db.begin_nested():
            moved = db.execute(update(SubscriptionOrder).where(
                SubscriptionOrder.id == order.id,
                SubscriptionOrder.status.in_([OrderStatus.CREATED.value, OrderStatus.EXPIRED.value]))
                .values(status=OrderStatus.CAPTURED.value, provider_payment_id=payment_id, captured_at=now,
                        updated_at=now).execution_options(synchronize_session=False)).rowcount  # type: ignore
    except IntegrityError:  # this payment id already captured another order
        return Verification(order, "payment_mismatch")
    db.refresh(order)
    if moved != 1:
        return Verification(order, "duplicate" if order.provider_payment_id == payment_id else "payment_mismatch")
    end = _activate(db, order, now, settings)
    order.period_end_after = end
    db.flush()
    _event(db, "subscription.captured", "system", order.id, now, {"source": source, "plan": order.plan})
    _event(db, "subscription.activated", "system", order.auth_subject, now, {"order_id": order.id,
                                                                             "period_end": _iso(end)})
    return Verification(order, "captured")


def _reported(order: SubscriptionOrder, reported: ProviderPayment, now: datetime, db: Session, settings: Any,
              source: str) -> Verification:
    if reported.order_id is not None and reported.order_id != order.provider_order_id:
        return Verification(order, "payment_mismatch")
    if reported.amount_minor is not None and (reported.amount_minor != order.amount_minor
                                              or (reported.currency or order.currency) != order.currency):
        return Verification(order, "amount_mismatch")
    if reported.captured:
        return capture(db, order, reported.id, now, settings, source)
    return Verification(order, "failed" if reported.status == "failed" else "capture_pending")


def verify(db: Session, provider: PaymentProvider, *, subject: str, order_id: str, provider_order_id: str,
           provider_payment_id: str, signature: str, now: datetime, settings: Any) -> Verification:
    order = db.get(SubscriptionOrder, order_id)
    if order is None or order.auth_subject != subject:
        raise ApiError(ErrorCode.NOT_FOUND, "Order not found.", details={"reason": "order_not_found"})
    if provider_order_id != order.provider_order_id or not provider.verify_payment_signature(
            order.provider_order_id, provider_payment_id, signature):
        _event(db, "subscription.signature_invalid", subject, order.id, now, {"payment_id": provider_payment_id})
        db.commit()  # keep the audit record of the refused attempt
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
            "loc": ["body", "signature"], "msg": "The payment signature is not valid.", "type": "signature_invalid"}])
    if order.status == OrderStatus.CAPTURED.value:
        # Cashfree's client names only the order; the webhook may already have captured the real payment id.
        if provider.name == "cashfree" and provider_payment_id == order.provider_order_id:
            return Verification(order, "duplicate")
        return capture(db, order, provider_payment_id, now, settings, "client")
    if order.status == OrderStatus.CREATED.value and _aware(order.expires_at) <= _aware(now):
        pass  # the provider is still asked: money taken after expiry still activates (module rules)
    try:
        reported = provider.fetch_payment(provider_payment_id)
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    return _reported(order, reported, now, db, settings, "client")


def capture_from_webhook(db: Session, *, provider_order_id: str | None, payment_id: str | None, amount: Any,
                         currency: Any, failed: bool, now: datetime, settings: Any) -> str | None:
    """The existing payment webhook route hands over events of orders that are not job payments. None: not a
    subscription order either. The webhook signature was already checked by the caller."""
    if not provider_order_id or not payment_id:
        return None
    order = db.scalar(select(SubscriptionOrder).where(SubscriptionOrder.provider_order_id == provider_order_id))
    if order is None:
        return None
    if failed:
        _event(db, "subscription.payment_failed", "system", order.id, now, {"payment_id": payment_id})
        return "processed"
    reported = ProviderPayment(id=payment_id, status="captured", order_id=provider_order_id,
                               amount_minor=amount if isinstance(amount, int) and not isinstance(amount, bool) else -1,
                               currency=currency if isinstance(currency, str) else None)
    _reported(order, reported, now, db, settings, "webhook")
    return "processed"


# --- the scheduler task -----------------------------------------------------------------------------------------


def expire(database: Any, now: datetime, limit: int = 500) -> dict[str, list[str]]:
    """`subscription_expiry` (no grace): ACTIVE past `expires_at` and TRIAL past `trial_ends_at` -> EXPIRED; CREATED
    orders past `expires_at` -> EXPIRED. Each with an audit event."""
    result: dict[str, list[str]] = {"subscriptions": [], "orders": []}
    with database.session_factory() as session, session.begin():
        for sub in session.scalars(select(WorkerSubscription).where(
                WorkerSubscription.status.in_([SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value]))
                .order_by(WorkerSubscription.id).limit(limit)):
            if subscription_state(sub, now) == "expired":
                sub.status, sub.updated_at = SubscriptionStatus.EXPIRED.value, now
                _event(session, "subscription.expired", "system", sub.auth_subject, now, {"plan": sub.plan})
                result["subscriptions"].append(sub.id)
        for order in session.scalars(select(SubscriptionOrder).where(
                SubscriptionOrder.status == OrderStatus.CREATED.value, SubscriptionOrder.expires_at <= now)
                .order_by(SubscriptionOrder.expires_at).limit(limit)):
            order.status, order.updated_at = OrderStatus.EXPIRED.value, now
            result["orders"].append(order.id)
    return result
