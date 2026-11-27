"""Stage 3 FIN-PAY-006 routes (contract section 16.2). Mounted only while REGULAR_ONLINE_PAYMENT_ENABLED (404 otherwise)
and a payment provider is configured.

Service realm (Cloud Functions callable `regularCreatePaymentOrder`, ADR-28; only with INTERNAL_SERVICE_AUTH_PROVIDER):
    POST /internal/regular/orders {booking_id, customer_uid, amount_minor}, Idempotency-Key   E-381a
    GET  /internal/regular/payment-events?after=&limit=                                       C8 pull (T2-86)
Customer (Firebase customer sign-in; the order owner is the token's uid):
    POST /customer/regular/orders/{order_id}/verify {provider_order_id, provider_payment_id, signature}   E-381b [R]
Webhook: the existing `/webhooks/{provider}` route (E-381c) captures orders with `notes.kind = "regular"`.
Staff:
    GET  /operations/regular/payments?status=&booking_id=&limit=&offset=   FO, FA, BO, DH(D3/D7), SA, AU (view)"""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from app.auth.staff_roles import StaffActor, require_staff_role
from app.consent.service_auth import InternalService
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.identity import RevocationCheckedCustomerIdentity
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.payments.router import Provider
from app.regular_pay import service
from app.regular_pay.models import RegularPaymentOrder
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.router import heads

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
BookingId = Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
Uid = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
ProviderId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Signature = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]

internal_router = APIRouter(prefix="/internal/regular", tags=["internal"])
customer_router = APIRouter(prefix="/customer/regular", tags=["customer"])
staff_router = APIRouter(prefix="/operations/regular", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]


def _order_view(order: RegularPaymentOrder, now: datetime) -> dict[str, Any]:
    return {"order_id": order.id, "booking_id": order.booking_id, "amount_minor": order.amount_minor,
            "currency": order.currency, "status": service.live_status(order, now),
            "provider_order_id": order.provider_order_id, "created_at": service.iso(order.created_at),
            "expires_at": service.iso(order.expires_at), "captured_at": service.iso(order.captured_at)}


# --- service realm ----------------------------------------------------------------------------------------------


class OrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    booking_id: BookingId
    customer_uid: Uid
    amount_minor: Annotated[int, Field(ge=1, le=10_000_000_000, strict=True)]


@internal_router.post("/orders", status_code=201)
def create_order(body: OrderBody, request: Request, key: IdempotencyKey, caller: InternalService, db: DbSession,
                 now: Now, provider: Provider, response: Response) -> dict[str, Any]:
    """E-381a: 201 `{order_id, provider_order_id, amount_minor, currency, expires_at, booking_id, key_id, reused}` (the
    open order of the booking is answered again: 200, `reused: true`); 409 `already_captured`, `booking_not_payable`
    (`why`); 503. A repeat of the same Idempotency-Key answers the first result."""
    minutes = request.app.state.settings.regular_order_expiry_minutes

    def produce() -> tuple[int, Any]:
        order, reused = service.create_order(db, provider, booking_id=body.booking_id, customer_uid=body.customer_uid,
                                             amount_minor=body.amount_minor, now=now, expiry_minutes=minutes)
        return (200 if reused else 201), {
            "order_id": order.id, "provider_order_id": order.provider_order_id, "amount_minor": order.amount_minor,
            "currency": order.currency, "expires_at": service.iso(order.expires_at), "booking_id": order.booking_id,
            "key_id": provider.key_id, "reused": reused}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="internal.regular.order", actor=caller.name, key=key,
                                           body=body.model_dump(), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@internal_router.get("/payment-events")
def payment_events(_caller: InternalService, db: DbSession,
                   after: Annotated[str, Query(max_length=20, pattern=r"^[0-9]*$")] = "",
                   limit: Annotated[int, Query(ge=1, le=100)] = 100) -> dict[str, Any]:
    """C8 (T2-86): `{events: [{event_id, type, booking_id, order_id, amount_minor, captured_at}], next_cursor}`, oldest
    first. The cursor is opaque; "" = from the start; the same `next_cursor` comes back when nothing is new."""
    rows = service.events_after(db, int(after) if after else 0, limit)
    return {"events": [{"event_id": f"rpe-{r.seq}", "type": r.event_type, "booking_id": r.booking_id,
                        "order_id": r.order_id, "amount_minor": r.amount_minor,
                        "captured_at": service.iso(r.captured_at)} for r in rows],
            "next_cursor": str(rows[-1].seq) if rows else (after or "")}


# --- customer ---------------------------------------------------------------------------------------------------


class VerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_order_id: ProviderId
    provider_payment_id: ProviderId
    signature: Signature


@customer_router.post("/orders/{order_id}/verify")
def verify_order(order_id: Annotated[str, StringConstraints(max_length=64)], body: VerifyBody,
                 identity: RevocationCheckedCustomerIdentity, db: DbSession, now: Now,
                 provider: Provider) -> dict[str, Any]:
    """E-381b: 200 `{order_id, status, outcome, booking_id}` (outcome captured | duplicate | capture_pending | failed);
    404 `order_not_found` (unknown or another customer's); 409 `already_captured` (another payment), `amount_mismatch`,
    `order_expired`; 422 `signature_invalid` (logged); 503."""
    result = service.verify(db, provider, customer_uid=identity.subject, order_id=order_id,
                            provider_order_id=body.provider_order_id, provider_payment_id=body.provider_payment_id,
                            signature=body.signature, now=now)
    refusal = {"payment_mismatch": "already_captured", "amount_mismatch": "amount_mismatch",
               "order_expired": "order_expired"}.get(result.outcome)
    if refusal is not None:
        db.commit()  # what happened stays audited; nothing was captured
        raise ApiError(ErrorCode.CONFLICT, "The payment does not match this order.", details={"reason": refusal})
    order = result.order
    return {"order_id": order.id, "status": service.live_status(order, now), "outcome": result.outcome,
            "booking_id": order.booking_id}


# --- staff ------------------------------------------------------------------------------------------------------


@staff_router.get("/payments")
def regular_payments(actor: AnyStaff, db: DbSession, now: Now,
                     status: Literal["created", "captured", "expired", "failed"] | None = None,
                     booking_id: Annotated[str | None, Query(max_length=100)] = None,
                     limit: Annotated[int, Query(ge=1, le=100)] = 50,
                     offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """Console (B: Regular payments view): orders newest first, no customer uid (masked view)."""
    if not (actor.roles & {R.FO, R.FA, R.BO, R.SA, R.AU} or heads(actor, "D3") or heads(actor, "D7")):
        raise ApiError(ErrorCode.FORBIDDEN, "Finance and Booking Operations see Regular payments.",
                       details={"reason": "department_scope"})
    query = select(RegularPaymentOrder)
    if booking_id is not None:
        query = query.where(RegularPaymentOrder.booking_id == booking_id)
    rows = list(db.scalars(query.order_by(RegularPaymentOrder.created_at.desc(), RegularPaymentOrder.id.desc())))
    items = [_order_view(o, now) for o in rows]
    if status is not None:  # on the live status (a created order past its expiry counts as expired)
        items = [i for i in items if i["status"] == status]
    captured = {}
    for o in rows:
        if o.status == "captured":
            captured[o.booking_id] = captured.get(o.booking_id, 0) + 1
    for i in items:
        i["second_capture"] = i["status"] == "captured" and captured.get(i["booking_id"], 0) > 1
    total = len(items)
    return {"items": items[offset:offset + limit], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total,
            "captured_minor": int(db.scalar(select(func.coalesce(func.sum(RegularPaymentOrder.amount_minor), 0)).where(
                RegularPaymentOrder.status == "captured")) or 0)}
