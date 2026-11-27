"""S1-T4 (PROPOSED contract R1 section 4): ToLet routes. Mounted only while TOLET_ENABLED (404 otherwise).

Customer (Firebase customer sign-in; the order owner is the token's uid):
    GET  /customer/tolet/plans                                   E-150
    POST /customer/tolet/orders/{order_id}/verify                E-152 [R] (revocation-checked sign-in)
    GET  /customer/tolet/orders?listing_id=                      E-153 own orders, newest first

Service realm (Cloud Functions, ADR-28; only with INTERNAL_SERVICE_AUTH_PROVIDER):
    POST /internal/tolet/orders          {listing_id, owner_uid, plan_code}, Idempotency-Key   E-151 (no amount)
    POST /internal/tolet/review-items    {listing_id, owner_uid, title, area_label, pincode?, photo_count, plan_code?,
                                          event}, Idempotency-Key                               E-154
    GET  /internal/tolet/events?after=&limit=                    the outbox (cursor = `next_cursor`)

Staff:
    GET  /operations/tolet/review-items?status=&limit=&offset=   E-155 CM, DH head of D1; AU (view)
    POST /operations/tolet/listings/{listing_id}/moderation      E-156 CM, DH head of D1
         {action: hide|restore|keep, reason_code, note?} (`note` required for `other`)

No owner contact data anywhere (the owner's uid is not shown to staff either)."""

import json
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.consent.service_auth import InternalService
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.identity import CurrentCustomerIdentity, RevocationCheckedCustomerIdentity
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.payments.router import Provider
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.tolet import service
from app.tolet.models import ToletListingState, ToletOrder, ToletOrderStatus, ToletReviewItem
from app.workers.dependencies import DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ListingId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128,
                                             pattern=r"^[A-Za-z0-9_-]+$")]
Uid = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^\S+$")]
ProviderId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Signature = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
MONEY_FIELDS = frozenset({"amount", "amount_minor", "price", "price_minor", "currency", "status", "total_minor",
                          "payment_status", "paymentStatus", "active_until"})

customer_router = APIRouter(prefix="/customer/tolet", tags=["tolet"])
internal_router = APIRouter(prefix="/internal/tolet", tags=["internal"])
staff_router = APIRouter(prefix="/operations/tolet", tags=["operations"])
QueueViewer = Annotated[StaffActor, Depends(require_staff_role(R.CM, R.DH, R.AU))]
Moderator = Annotated[StaffActor, Depends(require_staff_role(R.CM, R.DH))]


def _settings(request: Request) -> Any:
    return request.app.state.settings


# --- customer ---------------------------------------------------------------------------------------------------


@customer_router.get("/plans")
def list_plans(request: Request, _identity: CurrentCustomerIdentity) -> dict[str, Any]:
    """E-150. `price_status: provisional` until the owner confirms the values (P-53)."""
    return {"items": [{"plan_code": p.plan_code, "price_minor": p.price_minor, "currency": service.CURRENCY,
                       "photo_limit": p.photo_limit, "duration_days": p.duration_days, "price_status": "provisional"}
                      for p in service.plans(_settings(request))]}


class VerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_order_id: ProviderId
    provider_payment_id: ProviderId
    signature: Signature


@customer_router.post("/orders/{order_id}/verify")
def verify_order(order_id: str, body: VerifyBody, identity: RevocationCheckedCustomerIdentity, db: DbSession,
                 now: Now, provider: Provider) -> dict[str, Any]:
    """E-152: 200 `{order_id, status, outcome, listing_id, active_until}` (outcome captured | duplicate |
    capture_pending | failed); 404 `order_not_found` (unknown or another customer's); 409 `already_captured` (another
    payment), `amount_mismatch`, `order_expired`; 422 `signature_invalid` (logged); 503."""
    result = service.verify(db, provider, owner_uid=identity.subject, order_id=order_id,
                            provider_order_id=body.provider_order_id, provider_payment_id=body.provider_payment_id,
                            signature=body.signature, now=now)
    refusal = {"payment_mismatch": "already_captured", "amount_mismatch": "amount_mismatch",
               "order_expired": "order_expired"}.get(result.outcome)
    if refusal is not None:
        db.commit()  # what happened stays audited; nothing was activated
        raise ApiError(ErrorCode.CONFLICT, "The payment does not match this order.", details={"reason": refusal})
    order = result.order
    return {"order_id": order.id, "status": order.status, "outcome": result.outcome, "listing_id": order.listing_id,
            "active_until": service.iso(order.active_until)}


def _order_item(order: ToletOrder, now: datetime) -> dict[str, Any]:
    status = order.status
    if status == ToletOrderStatus.CREATED.value and service._aware(order.expires_at) <= service._aware(now):
        status = ToletOrderStatus.EXPIRED.value  # computed from the clock; the task records it
    return {"order_id": order.id, "listing_id": order.listing_id, "plan_code": order.plan_code,
            "amount_minor": order.amount_minor, "currency": order.currency, "status": status,
            "created_at": service.iso(order.created_at), "expires_at": service.iso(order.expires_at),
            "captured_at": service.iso(order.captured_at), "active_until": service.iso(order.active_until)}


@customer_router.get("/orders")
def my_orders(identity: CurrentCustomerIdentity, db: DbSession, now: Now,
              listing_id: Annotated[str | None, Query(max_length=128)] = None) -> dict[str, Any]:
    """E-153: the caller's own orders, newest first."""
    query = select(ToletOrder).where(ToletOrder.owner_uid == identity.subject)
    if listing_id is not None:
        query = query.where(ToletOrder.listing_id == listing_id)
    rows = db.scalars(query.order_by(ToletOrder.created_at.desc(), ToletOrder.id).limit(100))
    return {"items": [_order_item(o, now) for o in rows]}


# --- service realm ----------------------------------------------------------------------------------------------


class OrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    listing_id: ListingId
    owner_uid: Uid
    plan_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]


def _order_body(body: Annotated[dict[str, Any], Body()]) -> OrderBody:
    """Any amount, price or status field is refused by name (422 `amount_not_allowed`)."""
    if not isinstance(body, dict):
        raise ApiError(ErrorCode.VALIDATION, "The body must be an object.")
    if MONEY_FIELDS & set(body):
        raise ApiError(ErrorCode.VALIDATION, "The amount is set by the server.", details={"reason": "amount_not_allowed"})
    return OrderBody.model_validate(body)


@internal_router.post("/orders", status_code=201)
def create_order(request: Request, key: IdempotencyKey, caller: InternalService, db: DbSession, now: Now,
                 provider: Provider, response: Response, body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """E-151: 201 `{order_id, provider_order_id, amount_minor, currency, expires_at, listing_id, plan_code, key_id}` (an
    open order of the same listing, owner and plan is answered again); 409 `listing_not_owned`, `listing_hidden`; 422
    `amount_not_allowed`, `plan_unknown`; 503."""
    data = _order_body(body)
    settings = _settings(request)

    def produce() -> tuple[int, Any]:
        order = service.create_order(db, provider, listing_id=data.listing_id, owner_uid=data.owner_uid,
                                     plan_code=data.plan_code, now=now, settings=settings)
        return 201, {"order_id": order.id, "provider_order_id": order.provider_order_id,
                     "amount_minor": order.amount_minor, "currency": order.currency,
                     "expires_at": service.iso(order.expires_at), "listing_id": order.listing_id,
                     "plan_code": order.plan_code, "key_id": provider.key_id}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="internal.tolet.order", actor=caller.name, key=key,
                                           body=data.model_dump(), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    listing_id: ListingId
    owner_uid: Uid
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    area_label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    pincode: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{5}$")] | None = None
    photo_count: Annotated[int, Field(ge=0, le=100)]
    plan_code: Literal["free", "weekly", "monthly"] | None = None
    event: Literal["created", "edited"]


@internal_router.post("/review-items", status_code=201)
def add_review_item(body: ReviewBody, key: IdempotencyKey, caller: InternalService, db: DbSession, now: Now,
                    response: Response) -> dict[str, Any]:
    """E-154: 201 `{review_item_id}`; 409 `listing_not_owned`; 422 `contact_in_text` (a phone or e-mail in the
    title or area label)."""

    def produce() -> tuple[int, Any]:
        row = service.add_review_item(db, listing_id=body.listing_id, owner_uid=body.owner_uid, title=body.title,
                                      area_label=body.area_label, pincode=body.pincode, photo_count=body.photo_count,
                                      plan_code=body.plan_code, event=body.event, now=now)
        return 201, {"review_item_id": row.id}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="internal.tolet.review", actor=caller.name, key=key,
                                           body=body.model_dump(), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@internal_router.get("/events")
def list_events(_caller: InternalService, db: DbSession,
                after: Annotated[str, Query(max_length=20, pattern=r"^[0-9]*$")] = "",
                limit: Annotated[int, Query(ge=1, le=100)] = 100) -> dict[str, Any]:
    """The outbox, oldest first: `{events: [{event_id, type, listing_id, payload, created_at}], next_cursor}`. The
    cursor is opaque; "" = from the start; the same `next_cursor` comes back when nothing is new."""
    start = int(after) if after else 0
    rows = service.events_after(db, start, limit)
    return {"events": [{"event_id": f"tle-{r.seq}", "type": r.event_type, "listing_id": r.listing_id,
                        "payload": json.loads(r.payload), "created_at": service.iso(r.created_at)} for r in rows],
            "next_cursor": str(rows[-1].seq) if rows else (after or "")}


# --- staff ------------------------------------------------------------------------------------------------------


def _scope(actor: StaffActor, *, allow_auditor: bool) -> str | None:
    """CM (and AU for reads) as granted; a DH only as head of D1. Returns the department acted for."""
    if R.CM in actor.roles or (allow_auditor and R.AU in actor.roles):
        return None
    if acts_as_head_of(actor, Department.D1):
        return Department.D1.value
    raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                   details={"reason": "department_scope", "department": "D1"})


@staff_router.get("/review-items")
def review_queue(actor: QueueViewer, db: DbSession, status: Literal["open", "reviewed"] = "open",
                 limit: Annotated[int, Query(ge=1, le=100)] = 50,
                 offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """E-155, oldest first. No owner contact and no owner uid."""
    _scope(actor, allow_auditor=True)
    rows = list(db.scalars(select(ToletReviewItem).where(ToletReviewItem.status == status)
                           .order_by(ToletReviewItem.created_at, ToletReviewItem.id).offset(offset).limit(limit + 1)))
    page = rows[:limit]
    # CR-B-S2-1 / I-16: the listing's CURRENT moderation state (a reviewed item's `decision` is history only).
    states = {s.listing_id: s for s in db.scalars(select(ToletListingState).where(
        ToletListingState.listing_id.in_({r.listing_id for r in page})))} if page else {}

    def current(listing_id: str) -> dict[str, Any]:
        s = states.get(listing_id)
        return {"moderation_state": s.moderation_state if s else "visible",
                "moderated_by": s.moderated_by if s else None,
                "moderated_at": service.iso(s.moderated_at) if s and s.moderated_at else None,
                "moderation_reason": s.moderation_reason if s else None}

    return {"items": [{"review_item_id": r.id, "listing_id": r.listing_id, "title": r.title, "area_label": r.area_label,
                       "pincode": r.pincode, "photo_count": r.photo_count, "plan_code": r.plan_code, "event": r.event,
                       "status": r.status, "created_at": service.iso(r.created_at), "decision": r.decision,
                       "decided_at": service.iso(r.decided_at), **current(r.listing_id)} for r in page],
            "limit": limit, "offset": offset, "has_more": len(rows) > limit}


class ModerationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["hide", "restore", "keep"]
    reason_code: ReasonCode
    note: Annotated[str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] = None


@staff_router.post("/listings/{listing_id}/moderation")
def moderate(listing_id: str, body: ModerationBody, actor: Moderator, db: DbSession,
             now: Now) -> dict[str, Any]:
    """E-156: `{listing_id, moderation_state, changed, decided_by, decided_at}`; 404 `listing_unknown`; 422
    `note_required` (reason `other` without a note); 403 `department_scope`."""
    department = _scope(actor, allow_auditor=False)
    if body.reason_code == "other" and not body.note:
        raise ApiError(ErrorCode.VALIDATION, "A note is required for the reason `other`.",
                       details={"reason": "note_required"})
    state, changed = service.moderate(db, listing_id=listing_id, action=body.action, reason_code=body.reason_code,
                                      note=body.note, actor=actor.subject, roles=tuple(sorted(r.value for r in actor.roles)),
                                      department=department, now=now)
    return {"listing_id": listing_id, "moderation_state": state.moderation_state, "changed": changed,
            "decided_by": actor.subject, "decided_at": service.iso(now)}

