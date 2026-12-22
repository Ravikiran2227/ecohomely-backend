"""Instant Cycle 2 payment routes (INSTANT_PAYMENTS_ENABLED; absent — 404 —
while off). See `app/payments/service.py` for the rules.

Customer (`/api/v1/customer/...`, the customer principal, own bookings only):
- `GET  /customer/jobs/{id}/payment`         the booking's payment + checkout data
- `POST /customer/jobs/{id}/payment/verify`  the checkout callback (signature)

Provider (`/api/v1/webhooks/{provider}`): signature-authenticated, no bearer
token — the provider can't send one. Only the configured provider's name is
served (404 otherwise).

Operations (`/api/v1/dev/operations/...` re-mounted at `/api/v1/operations/...`):
- `GET  /operations/payments?job_id=&status=&limit=&offset=`
- `GET  /operations/payments/{id}`
- `GET  /operations/jobs/{id}/payment`
- `POST /operations/payments/{id}/refunds`   (Idempotency-Key required)
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.booking_schemas import CustomerBookingDetail
from app.customers.identity import SensitiveCustomer
from app.customers.router import IdempotencyKey
from app.jobs.enums import JobStatus
from app.jobs.transitions import load_job
from app.payments import service
from app.payments.models import Payment, PaymentKind, PaymentStatus, RefundReason, RequesterType
from app.payments.provider import PaymentProvider
from app.payments.views import (
    BookingPayment, CheckoutPayment, JobPaymentItem, OperationsPaymentResponse, PaymentAttemptResponse,
    RefundResponse, booking_payment, checkout_from, job_payments,
)
from app.workers.dependencies import DbSession


def get_payment_provider(request: Request) -> PaymentProvider:
    provider = getattr(request.app.state, "payment_provider", None)
    if provider is None:  # pragma: no cover - the routes are mounted only with a provider
        raise ApiError(ErrorCode.UNAVAILABLE, service.PROVIDER_UNAVAILABLE)
    return provider


Provider = Annotated[PaymentProvider, Depends(get_payment_provider)]

# --- Customer ----------------------------------------------------------------------------------------

customer_router = APIRouter(prefix="/customer", tags=["customer"])


class CustomerPaymentView(BaseModel):
    """`payment` null: the booking has no online payment. `checkout`: present
    only while the payment awaits the customer (`created`)."""

    booking_id: str
    payment: BookingPayment | None
    checkout: CheckoutPayment | None
    # T-M3 (contract E-43 / E-74; additive): every payment of the job by kind with its checkout while it awaits the
    # customer, and the kind that is due now (advance / balance / extra), else null.
    job_id: str | None = None
    due_kind: str | None = None
    payments: list[JobPaymentItem] = []


class PaymentVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_order_id: str = Field(min_length=1, max_length=64)
    provider_payment_id: str = Field(min_length=1, max_length=64)
    signature: str = Field(min_length=1, max_length=256)


class PaymentVerifyResult(BaseModel):
    outcome: Literal["captured", "duplicate", "late_capture", "payment_mismatch", "amount_mismatch",
                     "capture_pending", "failed"]
    booking: CustomerBookingDetail


def _view(db: DbSession, job_id: str, provider: PaymentProvider, now: datetime) -> CustomerPaymentView:
    job = load_job(db, job_id)
    payment = service.payment_for_job(db, job.id)
    # No checkout once the order has expired (the expiry run then cancels the booking).
    checkout = (checkout_from(payment, provider.key_id)
                if payment is not None and payment.status == PaymentStatus.CREATED.value
                and not service.is_expired(payment, now) else None)
    items = [JobPaymentItem(**{**item.model_dump(), "checkout": item.checkout if (
        item.status == "created" and not _item_expired(db, item.id, now)) else None})
        for item in (job_payments(db, job) or [])]
    return CustomerPaymentView(booking_id=job.id, payment=booking_payment(db, job), checkout=checkout, job_id=job.id,
                               due_kind=_due_kind(db, job.id, now), payments=items)


def _due_kind(db: DbSession, job_id: str, now: datetime) -> str | None:
    """The first kind (advance, balance, extra) with a live order awaiting the customer."""
    live = [p for p in service.job_payments_by_kind(db, job_id)
            if p.status == PaymentStatus.CREATED.value and not service.is_expired(p, now)]
    return live[0].kind if live else None


def _item_expired(db: DbSession, payment_id: str, now: datetime) -> bool:
    payment = db.get(Payment, payment_id)
    return payment is not None and service.is_expired(payment, now)


@customer_router.get("/jobs/{job_id}/payment", response_model=CustomerPaymentView)
def get_payment(job_id: str, request: Request, customer: SensitiveCustomer, db: DbSession, provider: Provider,
                now: Now) -> CustomerPaymentView:
    """404 unknown · 403 another customer's booking. R1 identity (O-5): a
    payment route (it hands out checkout data), so the session is
    revocation-checked (401 revoked / disabled, 503 check unavailable)."""
    job = customers.owned_job(db, customer.id, job_id)
    # T-M3 (E-74, D5): a balance or extra order that expired unpaid is RE-ISSUED here (the same amount, a new order, 15
    # minutes) while the job still needs it; the answer then carries the new checkout.
    if job.status in (JobStatus.ARRIVED.value, JobStatus.SCOPE_CONFIRMED.value, JobStatus.IN_PROGRESS.value,
                      JobStatus.CHECKLIST_COMPLETED.value):
        minutes = request.app.state.settings.instant_balance_order_expiry_minutes
        for kind in (PaymentKind.BALANCE, PaymentKind.EXTRA):
            service.reissue_if_expired(db, job, kind, provider, now, minutes)
    return _view(db, job_id, provider, now)


class CheckoutSession(BaseModel):
    provider: str
    provider_order_id: str
    payment_session_id: str
    environment: str


@customer_router.get("/payments/{provider_order_id}/session", response_model=CheckoutSession)
def get_checkout_session(provider_order_id: str, customer: SensitiveCustomer, db: DbSession, provider: Provider,
                         now: Now) -> CheckoutSession:
    """Cashfree only: the `payment_session_id` of one of the customer's own orders that still awaits payment (404 for
    other providers, unknown or another customer's order; 409 when it no longer awaits payment). The session is
    fetched from Cashfree on each call and never stored."""
    session_for = getattr(provider, "checkout_session", None)
    payment = db.scalar(select(Payment).where(Payment.provider_order_id == provider_order_id)) \
        if session_for is not None else None
    if payment is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    customers.owned_job(db, customer.id, payment.job_id)  # 404 / 403 for another customer's booking
    if payment.status != PaymentStatus.CREATED.value or service.is_expired(payment, now):
        raise ApiError(ErrorCode.CONFLICT, "This payment no longer awaits payment.")
    try:
        session = session_for(payment.provider_order_id)
    except service.PaymentProviderError:
        raise ApiError(ErrorCode.UNAVAILABLE, service.PROVIDER_UNAVAILABLE) from None
    return CheckoutSession(provider=provider.name, provider_order_id=payment.provider_order_id,
                           payment_session_id=session, environment=getattr(provider, "environment", ""))


@customer_router.post("/jobs/{job_id}/payment/verify", response_model=PaymentVerifyResult)
def verify_payment(job_id: str, body: Annotated[PaymentVerifyRequest, Body()], customer: SensitiveCustomer,
                   db: DbSession, now: Now, provider: Provider) -> PaymentVerifyResult:
    """The checkout callback. 200 with the outcome (a replay is `duplicate`).
    404 / 403 as for the booking · 409 no payment on this booking · 422
    `order_mismatch` / `signature_invalid` (the refused attempt is recorded).
    R1 identity (O-5): revocation-checked, as `get_payment`."""
    job = customers.owned_job(db, customer.id, job_id)
    result = service.verify_checkout(db, job, provider, body.provider_order_id, body.provider_payment_id,
                                     body.signature, now, customers.customer_actor(customer.id))
    db.refresh(job)
    return PaymentVerifyResult(outcome=result.outcome.value,  # type: ignore[arg-type]
                               booking=CustomerBookingDetail.from_job(job))


# --- Provider webhook --------------------------------------------------------------------------------

webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class WebhookAck(BaseModel):
    status: Literal["processed", "ignored", "duplicate"]


@webhook_router.post("/{provider_name}", response_model=WebhookAck)
async def receive_webhook(provider_name: str, request: Request, provider: Provider, db: DbSession, now: Now,
                          x_razorpay_signature: Annotated[str | None, Header()] = None,
                          x_razorpay_event_id: Annotated[str | None, Header()] = None,
                          x_webhook_signature: Annotated[str | None, Header()] = None,
                          x_webhook_timestamp: Annotated[str | None, Header()] = None) -> WebhookAck:
    """200 `processed` / `ignored` / `duplicate` (a redelivery). 401 missing
    or invalid signature (nothing recorded) · 404 not the configured
    provider · 422 not a payment event. The body is read raw: the signature
    is over the exact bytes."""
    if provider_name != provider.name:
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    raw = await request.body()
    if len(raw) > 256 * 1024:
        raise ApiError(ErrorCode.VALIDATION, "The webhook body is too large.")
    settings = getattr(request.app.state, "settings", None)
    signature = x_razorpay_signature
    if provider.name == "cashfree":  # signed over timestamp + body: the provider reads "<timestamp>:<signature>"
        signature = f"{x_webhook_timestamp}:{x_webhook_signature}" if x_webhook_timestamp and x_webhook_signature \
            else None
    result = service.handle_webhook(db, provider, raw, signature, x_razorpay_event_id, now,
                                    settings=settings if (getattr(settings, "subscription_billing_enabled", False)
                                                          or getattr(settings, "tolet_enabled", False)
                                                          or getattr(settings, "regular_online_payment_enabled", False))
                                    else None)  # S1-T3 / S1-T4 / FIN-PAY-006: these orders share the webhook
    return WebhookAck(status=result.outcome)  # type: ignore[arg-type]


# --- Operations --------------------------------------------------------------------------------------

operations_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])


def _operations_payment(db: DbSession, payment: Payment) -> OperationsPaymentResponse:
    return OperationsPaymentResponse(
        id=payment.id, job_id=payment.job_id, provider=payment.provider, provider_order_id=payment.provider_order_id,
        provider_payment_id=payment.provider_payment_id, amount_minor=payment.amount_minor,
        refunded_minor=payment.refunded_minor, refundable_minor=service.refundable_minor(payment),
        currency=payment.currency, status=payment.status, captured_at=payment.captured_at,
        created_at=payment.created_at, updated_at=payment.updated_at,
        refunds=[RefundResponse.of(r) for r in service.refunds_for(db, payment.id)],
        attempts=[PaymentAttemptResponse.of(a) for a in service.attempts_for(db, payment.id)])


class OperationsPaymentPage(BaseModel):
    items: list[OperationsPaymentResponse]
    limit: int
    offset: int
    total: int
    has_more: bool


@operations_router.get("/payments", response_model=OperationsPaymentPage)
def list_payments(_: OperationsActor, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50,
                  offset: Annotated[int, Query(ge=0)] = 0,
                  job_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
                  status: Annotated[PaymentStatus | None, Query()] = None) -> OperationsPaymentPage:
    """Payments, newest first. Read-only."""
    conditions = []
    if job_id is not None:
        conditions.append(Payment.job_id == job_id)
    if status is not None:
        conditions.append(Payment.status == status.value)
    total = db.scalar(select(func.count()).select_from(Payment).where(*conditions)) or 0
    rows = db.scalars(select(Payment).where(*conditions).order_by(Payment.created_at.desc(), Payment.id.desc())
                      .limit(limit).offset(offset)).all()
    return OperationsPaymentPage(items=[_operations_payment(db, p) for p in rows], limit=limit, offset=offset,
                                 total=total, has_more=offset + len(rows) < total)


@operations_router.get("/payments/{payment_id}", response_model=OperationsPaymentResponse)
def get_payment_operations(payment_id: str, _: OperationsActor, db: DbSession) -> OperationsPaymentResponse:
    return _operations_payment(db, service.load_payment(db, payment_id))


@operations_router.get("/jobs/{job_id}/payment", response_model=OperationsPaymentResponse)
def get_job_payment(job_id: str, _: OperationsActor, db: DbSession) -> OperationsPaymentResponse:
    """404 unknown job, or a job without a payment."""
    job = load_job(db, job_id)
    payment = service.payment_for_job(db, job.id)
    if payment is None:
        raise ApiError(ErrorCode.NOT_FOUND, "This job has no payment.")
    return _operations_payment(db, payment)


class RefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_minor: int = Field(gt=0)
    reason: RefundReason


@operations_router.post("/payments/{payment_id}/refunds", response_model=RefundResponse, status_code=201)
def refund_payment(payment_id: str, body: Annotated[RefundRequest, Body()], key: IdempotencyKey,
                   actor: OperationsActor, db: DbSession, now: Now, provider: Provider) -> RefundResponse:
    """A manual refund. 201 · 404 unknown payment · 409 not captured / more
    than refundable / key reused for a different refund · 422 invalid body
    or key · 503 the provider is unavailable (nothing written). A replay of
    the same key and body returns the original refund."""
    if body.reason in (RefundReason.CANCELLATION, RefundReason.LATE_CAPTURE):
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
            "loc": ["body", "reason"], "msg": "This reason is recorded by the system only.", "type": "reason_reserved"}])
    service.load_payment(db, payment_id)
    refund = service.create_refund(db, payment_id, body.amount_minor, body.reason, RequesterType.OPERATIONS,
                                   actor.subject, key, provider, now)
    return RefundResponse.of(refund)

