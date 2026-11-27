"""Stage 3 AMC routes (contract 16.1, E-380). Mounted only while CUSTOMER_SUBSCRIPTIONS_ENABLED (404 otherwise) and a
payment provider exists (pay per visit: every visit is a paid scheduled booking).

Customer (the Instant customer account, as `POST /customer/jobs`):
    GET  /customer/subscription-plans?pincode=                         E-380a
    POST /customer/subscriptions  (Idempotency-Key)                    E-380b [R]
    GET  /customer/subscriptions, /customer/subscriptions/{id}         E-380c
    POST /customer/subscriptions/{id}/pause {until}  (Idempotency-Key) E-380d [R]
    POST /customer/subscriptions/{id}/cancel {reason_code}  (Idem.)    E-380d [R]
Staff:
    GET  /operations/customer-subscriptions?status=&pincode=           E-380e: CM, BO, IO, FO, FA, DH(D1/D3/D4/D7), AU;
                                                                        customer masked, no address, no pin"""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.amc import service
from app.amc.models import CustomerSubscription
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.identity import CurrentCustomer, SensitiveCustomer
from app.customers.models import Customer
from app.customers.router import IdempotencyKey, LaunchedPackageServices, ServiceArea
from app.customers.schemas import Address, Area, Instructions, Pincode
from app.idempotency.service import run_once
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.router import heads

customer_router = APIRouter(prefix="/customer", tags=["customer"])
staff_router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
SubId = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^cs-[a-f0-9]+$")]
# Money is never accepted from the customer (contract 16.1): any of these keys is 422 `amount_not_allowed`.
MONEY_KEYS = ("amount", "price", "total", "advance", "fee", "minor", "paise")


def _money_key(raw: dict[str, Any]) -> str | None:
    return next((k for k in raw if any(m in str(k).lower() for m in MONEY_KEYS)), None)


def _validated(model: type[BaseModel], raw: Any) -> Any:
    """The body as `model`; a body naming any money field is 422 `amount_not_allowed` before anything else."""
    if not isinstance(raw, dict):
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details={"reason": "body_not_object"})
    money = _money_key(raw)
    if money is not None:
        raise ApiError(ErrorCode.VALIDATION, "A subscription never takes an amount; prices come from the server.",
                       details={"reason": "amount_not_allowed", "field": money})
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.",
                       details=[{"loc": ["body", *e["loc"]], "msg": e["msg"], "type": e["type"]}
                                for e in exc.errors()]) from None


def _sub_view(db: Any, sub: CustomerSubscription, *, with_visits: bool) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": sub.id, "plan_code": sub.plan_code, "status": sub.status, "service": sub.service_id,
        "package": sub.package_id, "visits_per_period": sub.visits_per_period, "period": sub.period,
        "preferred_weekday": sub.preferred_weekday, "preferred_window": sub.preferred_window,
        "pincode": sub.pincode, "address": sub.address, "area": sub.area,
        "paused_until": sub.paused_until.isoformat() if sub.paused_until else None,
        "cancel_reason": sub.cancel_reason, "cancelled_at": service.iso(sub.cancelled_at),
        "next_visits": [{"scheduled_at": service.iso(at)} for at in service.upcoming(sub)],
        "created_at": service.iso(sub.created_at)}
    if with_visits:
        view["visits"] = [service.visit_view(db, v) for v in service.visits_of(db, sub.id)]
    return view


# --- customer ----------------------------------------------------------------------------------------------------


@customer_router.get("/subscription-plans")
def subscription_plans(request: Request, _: CurrentCustomer, launched: LaunchedPackageServices,
                       pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None) -> dict[str, Any]:
    """E-380a: `{plans: [{plan_code, service, package, quantity, visits_per_period, period, per_visit_price_minor,
    per_visit_advance_minor, currency, price_status, plan_status}], payment: "per_visit"}`. The per-visit price is the
    price book's (GST included); a plan of an unpriced package says `price_status: unpriced` and cannot be taken.
    `pincode` is checked for shape and echoed: whether a visit can be booked there is decided per visit (E-42)."""
    gst = request.app.state.settings.instant_gst_rate_bps
    return {"plans": [service.plan_view(p, gst) for p in service.offered_plans(launched)], "payment": "per_visit",
            "pincode": pincode}


class SubscribeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]
    pincode: Pincode
    preferred_weekday: Annotated[int, Field(ge=0, le=6, strict=True)]  # 0 = Monday
    preferred_window: Literal["morning", "afternoon", "evening"]
    # 05 as built (CR-T63): a visit is a normal booking, so the address the professional goes to is required.
    address: Address
    area: Area
    instructions: Instructions = ""


@customer_router.post("/subscriptions", status_code=201)
def subscribe(raw: Annotated[Any, Body()], key: IdempotencyKey, customer: SensitiveCustomer, db: DbSession, now: Now,
              request: Request, response: Response, launched: LaunchedPackageServices,
              service_area: ServiceArea) -> dict[str, Any]:
    """E-380b: 201 `{id, status: "active", plan_code, next_visits: [{scheduled_at}]}`; the same key and body answer
    the first result (200). 422 `amount_not_allowed`, `plan_unknown`, `plan_not_priced`, the service-area refusal;
    409 `subscription_exists` (same plan and address), `idempotency_key_reused`."""
    body: SubscribeBody = _validated(SubscribeBody, raw)
    gst = request.app.state.settings.instant_gst_rate_bps

    def produce() -> tuple[int, Any]:
        sub = service.create_subscription(db, customer, service.NewSubscription(**body.model_dump()), now,
                                          launched=launched, gst_rate_bps=gst, service_area=service_area)
        return 201, {"id": sub.id, "status": sub.status, "plan_code": sub.plan_code,
                     "next_visits": [{"scheduled_at": service.iso(at)} for at in service.upcoming(sub)]}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="customer.amc.subscribe", actor=customer.id, key=key,
                                           body=body.model_dump(), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@customer_router.get("/subscriptions")
def my_subscriptions(customer: CurrentCustomer, db: DbSession) -> dict[str, Any]:
    """E-380c: own subscriptions, newest first, with their upcoming visits."""
    from sqlalchemy import select

    rows = db.scalars(select(CustomerSubscription).where(CustomerSubscription.customer_id == customer.id).order_by(
        CustomerSubscription.created_at.desc(), CustomerSubscription.id.desc()))
    return {"items": [_sub_view(db, s, with_visits=False) for s in rows]}


@customer_router.get("/subscriptions/{sub_id}")
def my_subscription(sub_id: SubId, customer: CurrentCustomer, db: DbSession) -> dict[str, Any]:
    """E-380c: one own subscription with every visit (job id, job status, advance payment status, or skip reason).
    404 `subscription_not_found` (unknown or another customer's)."""
    return _sub_view(db, service.owned(db, customer.id, sub_id), with_visits=True)


class PauseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    until: date  # IST date; visits before it are skipped; the subscription resumes on it


class CancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Literal["no_longer_needed", "moving", "price", "quality", "schedule", "other"]


def _command(db: Any, customer: Customer, key: str, scope: str, body: BaseModel, now: datetime, response: Response,
             act: Any) -> dict[str, Any]:
    def produce() -> tuple[int, Any]:
        sub = act()
        return 200, _sub_view(db, sub, with_visits=False)

    with _refusals_roll_back(db):
        code, payload, _replayed = run_once(db, scope=scope, actor=customer.id, key=key,
                                            body={"body": body.model_dump(mode="json"), "scope_id": scope}, now=now,
                                            produce=produce)
    response.status_code = code
    return payload


@customer_router.post("/subscriptions/{sub_id}/pause")
def pause_subscription(sub_id: SubId, body: PauseBody, key: IdempotencyKey, customer: SensitiveCustomer,
                       db: DbSession, now: Now, request: Request, response: Response) -> dict[str, Any]:
    """E-380d: 200 the subscription (`status: paused`, `paused_until`). 422 `pause_until_invalid` (after today, at most
    AMC_PAUSE_MAX_DAYS ahead); 409 `already_cancelled`, `state_changed`; 404 `subscription_not_found`. Already created
    visit jobs are not touched (the normal cancel rules apply to them)."""
    max_days = request.app.state.settings.amc_pause_max_days
    return _command(db, customer, key, f"customer.amc.pause:{sub_id}", body, now, response,
                    lambda: service.pause(db, customer, sub_id, body.until, now, max_days=max_days))


@customer_router.post("/subscriptions/{sub_id}/cancel")
def cancel_subscription(sub_id: SubId, body: CancelBody, key: IdempotencyKey, customer: SensitiveCustomer,
                        db: DbSession, now: Now, response: Response) -> dict[str, Any]:
    """E-380d: 200 the subscription (`status: cancelled`). Stops future visit creation; already created visit jobs
    follow the normal cancel rules (D6). 409 `already_cancelled`, `state_changed`; 404 `subscription_not_found`."""
    return _command(db, customer, key, f"customer.amc.cancel:{sub_id}", body, now, response,
                    lambda: service.cancel(db, customer, sub_id, body.reason_code, now))


# --- staff -------------------------------------------------------------------------------------------------------


def _masked(name: str) -> str:
    """`Ravi K.`: the first name and the initial of the last name (M)."""
    parts = name.split()
    return (parts[0] if parts else "Customer") + (f" {parts[-1][0]}." if len(parts) > 1 else "")


@staff_router.get("/customer-subscriptions")
def customer_subscriptions(actor: AnyStaff, db: DbSession,
                           status: Literal["active", "paused", "cancelled"] | None = None,
                           pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
                           limit: Annotated[int, Query(ge=1, le=100)] = 50,
                           offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """E-380e (AS-225): newest first. Customer masked (`Ravi K.`), no address and no pin; visit counts per outcome."""
    from sqlalchemy import func, select

    from app.amc.models import CustomerSubscriptionVisit as V

    if not (actor.roles & {R.CM, R.BO, R.IO, R.FO, R.FA, R.AU} or any(heads(actor, d) for d in ("D1", "D3", "D4",
                                                                                                "D7"))):
        raise ApiError(ErrorCode.FORBIDDEN, "Customer subscriptions are visible to CM, BO, IO, Finance, the heads of "
                       "D1/D3/D4/D7 and AU.", details={"reason": "department_scope"})
    query = select(CustomerSubscription, Customer.name).join(Customer, Customer.id == CustomerSubscription.customer_id)
    if status is not None:
        query = query.where(CustomerSubscription.status == status)
    if pincode is not None:
        query = query.where(CustomerSubscription.pincode == pincode)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = list(db.execute(query.order_by(CustomerSubscription.created_at.desc(), CustomerSubscription.id.desc())
                           .limit(limit).offset(offset)))
    counts: dict[tuple[str, str], int] = {}
    if rows:
        for sub_id, outcome, n in db.execute(select(V.subscription_id, V.outcome, func.count()).where(
                V.subscription_id.in_([s.id for s, _ in rows])).group_by(V.subscription_id, V.outcome)):
            counts[(sub_id, outcome)] = n
    items = [{"id": s.id, "customer": _masked(name), "plan_code": s.plan_code, "status": s.status,
              "pincode": s.pincode, "area": s.area, "preferred_weekday": s.preferred_weekday,
              "preferred_window": s.preferred_window,
              "paused_until": s.paused_until.isoformat() if s.paused_until else None,
              "cancel_reason": s.cancel_reason, "next_visit_at": None if s.status == "cancelled" else service.iso(
                  s.next_visit_at),
              "visits_created": counts.get((s.id, "created"), 0), "visits_skipped": counts.get((s.id, "skipped"), 0),
              "created_at": service.iso(s.created_at)} for s, name in rows]
    return {"items": items, "limit": limit, "offset": offset, "total": total, "has_more": offset + limit < total}

