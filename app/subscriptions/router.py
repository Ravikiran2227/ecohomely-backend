"""S1-T3 (PROPOSED contract R1 section 3): subscription billing routes. Mounted only while
SUBSCRIPTION_BILLING_ENABLED and a payment provider is configured. (E-146 `GET /worker/subscription` stays the gates
route; it answers the extended view while Teams or billing are on.)

Partner (applicant sign-in):
    POST /worker/subscription/orders                     {plan}, Idempotency-Key     E-147  [R] amount from config
    POST /worker/subscription/orders/{order_id}/verify   {provider_order_id, provider_payment_id, signature}   E-148

Staff:
    GET  /operations/subscriptions?status=&plan=&expiring_within_days=&limit=&offset=   E-149  FO, FA, PM, IO, SA,
         AU, DH head of D2 / D4 / D7 (CR-B16). Partner names masked; no phone.

Any amount, price or status field in a partner request is refused (422 `amount_not_allowed`)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.gates import service as gates
from app.gates.models import WorkerSubscription
from app.idempotency.service import run_once
from app.onboarding.identity import CurrentApplicant
from app.payments.provider import MockPaymentProvider, PaymentProvider, PaymentProviderError
from app.payments.router import Provider
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.subscriptions import service
from app.subscriptions.models import OrderStatus, SubscriptionOrder
from app.teams.router import _masked_name
from app.workers.dependencies import DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ProviderId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Signature = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


def _provider(request: Request, provider: Provider) -> PaymentProvider:
    """The configured provider, or the mock while SUBSCRIPTION_MOCK_PAYMENTS (test only; refused in production)."""
    return MockPaymentProvider() if request.app.state.settings.subscription_mock_payments else provider


SubscriptionProvider = Annotated[PaymentProvider, Depends(_provider)]
MONEY_FIELDS = frozenset({"amount", "amount_minor", "price", "price_minor", "currency", "status", "total_minor"})

partner_router = APIRouter(prefix="/worker/subscription", tags=["subscriptions"])
staff_router = APIRouter(prefix="/operations/subscriptions", tags=["operations"])
Viewer = Annotated[StaffActor, Depends(require_staff_role(R.FO, R.FA, R.PM, R.IO, R.SA, R.AU, R.DH))]


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _order_view(order: SubscriptionOrder, provider: Any) -> dict[str, Any]:
    return {"order_id": order.id, "plan": order.plan, "provider_order_id": order.provider_order_id,
            "amount_minor": order.amount_minor, "currency": order.currency, "status": order.status,
            "expires_at": _iso(order.expires_at),
            # CR-A11d: what the checkout needs (as E-43)
            "checkout": {"provider": provider.name, "key_id": provider.key_id, "order_id": order.provider_order_id,
                         "amount_minor": order.amount_minor}}


def _plan_body(body: Annotated[dict[str, Any], Body()]) -> Literal["solo", "team"]:
    """`{plan}` only. A money or status field is refused by name (422 `amount_not_allowed`), anything else unknown 422."""
    if not isinstance(body, dict):
        raise ApiError(ErrorCode.VALIDATION, "The body must be an object.")
    if MONEY_FIELDS & set(body):
        raise ApiError(ErrorCode.VALIDATION, "The amount is set by the server.", details={"reason": "amount_not_allowed"})
    if set(body) != {"plan"} or body["plan"] not in ("solo", "team"):
        raise ApiError(ErrorCode.VALIDATION, "Send only `plan`: solo or team.", details={"reason": "plan_unknown"})
    return body["plan"]


@partner_router.post("/orders", status_code=201)
def create_order(request: Request, key: IdempotencyKey, applicant: CurrentApplicant, db: DbSession, now: Now,
                 provider: SubscriptionProvider, response: Response, body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """E-147: 201 the order (an open order of the same plan is answered again); 403 `team_owner_only`; 409
    `gate_order` (gates 1-3), `renewal_not_open`; 422 `amount_not_allowed`, `plan_unknown`, `plan_not_allowed`; 503."""
    settings = request.app.state.settings
    plan = _plan_body(body)

    def produce() -> tuple[int, Any]:
        if settings.instant_gates_enforced:
            gates.ensure_gates_passed(db, applicant.uid, 4, now, required_documents=settings.kyc_required_documents)
        order = service.create_order(db, provider, subject=applicant.uid, plan=plan, now=now, settings=settings)
        return 201, _order_view(order, provider)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="worker.subscription.order", actor=applicant.uid, key=key,
                                           body={"plan": plan}, now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@partner_router.get("/orders/{order_id}/session")
def order_session(order_id: str, applicant: CurrentApplicant, db: DbSession, now: Now,
                  provider: SubscriptionProvider) -> dict[str, Any]:
    """Cashfree only: the `payment_session_id` of the partner's own order that still awaits payment (404 for other
    providers, unknown or another partner's order; 409 when it no longer awaits payment). Fetched, never stored."""
    session_for = getattr(provider, "checkout_session", None)
    order = db.get(SubscriptionOrder, order_id) if session_for is not None else None
    if order is None or order.auth_subject != applicant.uid:
        raise ApiError(ErrorCode.NOT_FOUND, "Order not found.", details={"reason": "order_not_found"})
    if order.status != OrderStatus.CREATED.value or service.is_past(order.expires_at, now):
        raise ApiError(ErrorCode.CONFLICT, "This order no longer awaits payment.", details={"reason": "order_expired"})
    try:
        session = session_for(order.provider_order_id)
    except PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, "The payment service is unavailable; try again shortly.") from None
    return {"provider": provider.name, "provider_order_id": order.provider_order_id, "payment_session_id": session,
            "environment": getattr(provider, "environment", "")}


class VerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_order_id: ProviderId
    provider_payment_id: ProviderId
    signature: Signature


@partner_router.post("/orders/{order_id}/verify")
def verify_order(order_id: str, body: VerifyBody, request: Request, applicant: CurrentApplicant, db: DbSession,
                 now: Now, provider: SubscriptionProvider) -> dict[str, Any]:
    """E-148: 200 `{outcome: captured|duplicate|capture_pending|failed, subscription}`; 404 `order_not_found`; 409
    `payment_mismatch` / `amount_mismatch` (nothing activated); 422 `signature_invalid` (logged); 503."""
    settings = request.app.state.settings
    result = service.verify(db, provider, subject=applicant.uid, order_id=order_id,
                            provider_order_id=body.provider_order_id, provider_payment_id=body.provider_payment_id,
                            signature=body.signature, now=now, settings=settings)
    if result.outcome in ("payment_mismatch", "amount_mismatch"):
        db.commit()  # the audit of what happened stays; the subscription is unchanged
        raise ApiError(ErrorCode.CONFLICT, "The payment does not match this order.",
                       details={"reason": result.outcome})
    return {"outcome": result.outcome, "order_id": result.order.id,
            "subscription": service.view(db, applicant.uid, now, settings)}


# --- staff (E-149) ----------------------------------------------------------------------------------------------


def _scope(actor: StaffActor) -> None:
    if actor.roles & {R.FO, R.FA, R.PM, R.IO, R.SA, R.AU}:
        return
    if not any(acts_as_head_of(actor, d) for d in (Department.D2, Department.D4, Department.D7)):
        raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                       details={"reason": "department_scope", "department": "D2/D4/D7"})


@staff_router.get("")
def list_subscriptions(actor: Viewer, db: DbSession, now: Now,
                       status: Literal["trial", "active", "expired"] | None = None,
                       plan: Literal["solo", "team"] | None = None,
                       expiring_within_days: Annotated[int | None, Query(ge=0, le=365)] = None,
                       limit: Annotated[int, Query(ge=1, le=100)] = 50,
                       offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _scope(actor)
    rows = list(db.scalars(select(WorkerSubscription).order_by(WorkerSubscription.created_at, WorkerSubscription.id)))
    items = []
    for sub in rows:
        state = gates.subscription_state(sub, now)
        end = sub.expires_at if state in ("active", "expired") else sub.trial_ends_at
        if status is not None and state != status:
            continue
        if plan is not None and sub.plan != plan:
            continue
        if expiring_within_days is not None and (state == "expired" or end is None or service._aware(end)
                                                 > service._aware(now) + timedelta(days=expiring_within_days)):
            continue
        last = db.scalar(select(SubscriptionOrder).where(SubscriptionOrder.auth_subject == sub.auth_subject,
                                                         SubscriptionOrder.status == OrderStatus.CAPTURED.value)
                         .order_by(SubscriptionOrder.captured_at.desc()).limit(1))
        items.append({"subscription_id": sub.id, "partner": _masked_name(db, sub.auth_subject),
                      "worker_id": sub.worker_id, "plan": sub.plan, "status": state,
                      "trial_ends_at": _iso(sub.trial_ends_at), "period_start": _iso(sub.period_start),
                      "period_end": _iso(sub.expires_at),
                      "last_payment": ({"order_id": last.id, "provider_payment_id": last.provider_payment_id,
                                        "amount_minor": last.amount_minor, "captured_at": _iso(last.captured_at)}
                                       if last is not None else None)})
    page = items[offset:offset + limit]
    return {"items": page, "limit": limit, "offset": offset, "total": len(items), "has_more": offset + len(page) < len(items)}
