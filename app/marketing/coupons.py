"""Coupons (contract 17.2, GRW-CPN-001; project-head changes C2, C3). Behind MARKETING_ENABLED + COUPONS_ENABLED.

Staff realm:
    POST /operations/coupons  (Idempotency-Key)                     E-360  MK (amounts only here, pending approval)
    POST /operations/coupons/{id}/decision {kind, decision, reason}  E-361  kind `coupon_offer`: DH(D8);
                                                                            kind `coupon_budget`: FA; neither the
                                                                            proposer, two different people
    POST /operations/coupons/{id}/stop                               E-364  MK, DH(D8)
    GET  /operations/coupons, GET /operations/coupons/{id}/redemptions  E-364  MK, DH(D8), FO, FA, AU
Customer:
    POST /customer/coupons/validate                                  E-362  rate-limited (COUPON_ATTEMPTS_PER_HOUR)
    E-42 `POST /customer/jobs` optional `coupon_code`                E-363  (`app.customers.service`)
Scheduler: task `coupon_redemption_sync` (also run before the redemptions list).

C2: the discount applies to the job total; advance = ceil(discounted total / 2) (split rule 50_50_v1), balance = the
rest; the partner fee is never reduced (it comes from the fee table, not the price). C3: every refusal to a customer is
one generic `not_applicable`. Money values exist only on approved coupons; COUPON_MIN_PAYABLE_MINOR (the smallest
discounted total) has no production default."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.identity import CurrentCustomer
from app.customers.models import Customer
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.jobs.models import Job
from app.marketing.coupon_models import CouponAttempt, CouponRedemption, MarketingCoupon
from app.marketing.coupon_models import CouponStatus as CS
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession
from app.workspace.router import heads

router = APIRouter(prefix="/operations", tags=["operations"])
customer_router = APIRouter(prefix="/customer/coupons", tags=["customer"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
Code = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=4, max_length=32,
                                        pattern=r"^[A-Za-z0-9]+$")]
Pincode = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{5}$")]
DEPARTMENT = "D8"
NOT_APPLICABLE = "not_applicable"
VALIDATED_WITHIN = timedelta(hours=1)  # a booking's coupon must have been validated by the same customer this recently
# Paise; used only while COUPON_MIN_PAYABLE_MINOR is unset (production refuses unset). Project-head decision 19 Nov
# 2026: 100 paise as the test value (OPEN for the owner).
MIN_PAYABLE_TEST_VALUE = 100


def _refuse(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).astimezone(UTC).isoformat()


def code_hash(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def min_payable(settings: Any) -> int:
    value = getattr(settings, "coupon_min_payable_minor", None)
    return MIN_PAYABLE_TEST_VALUE if value is None else int(value)


# --- the rule (shared by validate and booking) -------------------------------------------------------------------


def discount_for(coupon: MarketingCoupon, total_minor: int, floor_minor: int) -> int:
    """Percent: floor(total x value / 100); fixed: the value. Never below the payable floor; <= 0 = not applicable."""
    raw = total_minor * coupon.value // 100 if coupon.discount_type == "percent" else coupon.value
    return min(raw, total_minor - floor_minor)


def evaluate(db: Session, customer_id: str, code: str, *, total_minor: int, service_id: str, package_id: str,
             pincode: str | None, now: datetime, floor_minor: int, lock: bool = False
             ) -> tuple[MarketingCoupon, int] | None:
    """The coupon and its discount for this customer and order, or None (one generic answer to the customer, C3)."""
    query = select(MarketingCoupon).where(MarketingCoupon.code == code.strip().upper())
    coupon = db.scalar(query.with_for_update() if lock else query)
    if coupon is None or coupon.status != CS.LIVE.value:
        return None
    if not _aware(coupon.valid_from) <= now < _aware(coupon.valid_to):
        return None
    rules = coupon.eligible or {}
    if rules.get("customers") and customer_id not in rules["customers"]:  # 17.3 reward coupons (system-made only)
        return None
    if rules.get("products") and "instant" not in rules["products"]:
        return None
    if rules.get("services") and not {service_id.lower(), package_id.lower()} & {s.lower() for s in rules["services"]}:
        return None
    if rules.get("pincodes") and pincode not in rules["pincodes"]:
        return None
    if total_minor < coupon.min_order_minor:
        return None
    used = db.scalar(select(func.count()).select_from(CouponRedemption).where(
        CouponRedemption.coupon_id == coupon.id, CouponRedemption.customer_id == customer_id,
        CouponRedemption.status.in_(("reserved", "redeemed")))) or 0
    if used >= coupon.per_person_limit:
        return None
    discount = discount_for(coupon, total_minor, floor_minor)
    if discount <= 0 or coupon.spent_minor + discount > coupon.total_budget_minor:
        return None
    return coupon, discount


def not_applicable() -> ApiError:
    return ApiError(ErrorCode.VALIDATION, "This coupon cannot be applied.",
                    details={"reason": "coupon_not_applicable", "field": "coupon_code"})


def apply_to_new_job(db: Session, customer_id: str, code: str, job: Job, service_id: str, package_id: str,
                     pincode: str | None, now: datetime, floor_minor: int) -> tuple[MarketingCoupon, int]:
    """E-363 before the job row is inserted: the coupon must have been validated by this customer within the last
    hour (E-362; this keeps the booking route inside the validation rate limit), then re-evaluated with the coupon row
    locked. Sets the job's discount and the C2 split. 422 `coupon_not_applicable` (no detail)."""
    from app.pricing.price_book import split_minor

    if job.total_minor is None or job.advance_minor is None:
        raise not_applicable()
    validated = db.scalar(select(CouponAttempt.id).where(
        CouponAttempt.customer_id == customer_id, CouponAttempt.code_sha256 == code_hash(code),
        CouponAttempt.valid.is_(True), CouponAttempt.created_at >= now - VALIDATED_WITHIN).limit(1))
    if validated is None:
        raise not_applicable()
    found = evaluate(db, customer_id, code, total_minor=job.total_minor, service_id=service_id, package_id=package_id,
                     pincode=pincode, now=now, floor_minor=floor_minor, lock=True)
    if found is None:
        raise not_applicable()
    coupon, discount = found
    job.discount_minor = discount
    job.advance_minor, job.balance_minor = split_minor(job.total_minor - discount)
    return coupon, discount


def reserve(db: Session, coupon: MarketingCoupon, discount: int, job: Job, customer_id: str, now: datetime) -> None:
    """In the booking's transaction: the budget compare-and-set, then the reservation. A coupon whose remaining
    budget is below this discount stops itself (`budget_exhausted`)."""
    done = db.execute(update(MarketingCoupon).where(
        MarketingCoupon.id == coupon.id, MarketingCoupon.status == CS.LIVE.value,
        MarketingCoupon.spent_minor + discount <= MarketingCoupon.total_budget_minor).values(
        spent_minor=MarketingCoupon.spent_minor + discount, version=MarketingCoupon.version + 1,
        updated_at=now)).rowcount
    if done != 1:
        raise not_applicable()
    db.add(CouponRedemption(coupon_id=coupon.id, job_id=job.id, customer_id=customer_id, discount_minor=discount,
                            status="reserved", created_at=now, updated_at=now))
    db.flush()
    db.refresh(coupon)
    audit(db, kind="coupon.reserved", actor=f"customer:{customer_id}", subject=coupon.id, now=now, roles=(),
          department=DEPARTMENT, after={"job_id": job.id, "discount_minor": discount})
    if coupon.total_budget_minor - coupon.spent_minor < discount:
        db.execute(update(MarketingCoupon).where(MarketingCoupon.id == coupon.id,
                                                 MarketingCoupon.status == CS.LIVE.value).values(
            status=CS.STOPPED.value, stopped_by="system", stopped_at=now, stop_reason="budget_exhausted",
            version=MarketingCoupon.version + 1, updated_at=now))
        audit(db, kind="coupon.budget_exhausted", actor="system", subject=coupon.id, now=now, roles=(),
              department=DEPARTMENT)


def sync_redemptions(db: Session, now: datetime) -> dict[str, int]:
    """reserved -> redeemed once the advance is captured (or the job completed without a payment); reserved ->
    cancelled (`released_unpaid`, budget released) when the job was cancelled before any capture; redeemed ->
    cancelled (`full_refund`, budget released: project-head decision 19 Nov 2026, C2) when every captured payment of
    the job was refunded in full. A partial refund keeps the redemption."""
    from app.payments.models import Payment

    counts = {"redeemed": 0, "released": 0, "refunded": 0}
    rows = list(db.scalars(select(CouponRedemption).where(CouponRedemption.status.in_(("reserved", "redeemed")))))
    for row in rows:
        job = db.get(Job, row.job_id)
        payments = list(db.scalars(select(Payment).where(Payment.job_id == row.job_id)))
        paid = [p for p in payments if p.status in ("captured", "partially_refunded", "refunded")]
        if row.status == "reserved":
            if paid or (not payments and job is not None and job.status == "completed"):
                row.status, row.updated_at = "redeemed", now
                counts["redeemed"] += 1
            elif job is not None and job.status == "cancelled":
                row.status, row.cancel_reason, row.updated_at = "cancelled", "released_unpaid", now
                db.execute(update(MarketingCoupon).where(MarketingCoupon.id == row.coupon_id).values(
                    spent_minor=MarketingCoupon.spent_minor - row.discount_minor,
                    version=MarketingCoupon.version + 1, updated_at=now))
                counts["released"] += 1
                continue
        if row.status == "redeemed" and paid and all(p.status == "refunded" for p in paid):
            # Project-head decision 19 Nov 2026 (C2): a full refund returns the redemption to the budget.
            row.status, row.cancel_reason, row.updated_at = "cancelled", "full_refund", now
            db.execute(update(MarketingCoupon).where(MarketingCoupon.id == row.coupon_id).values(
                spent_minor=MarketingCoupon.spent_minor - row.discount_minor,
                version=MarketingCoupon.version + 1, updated_at=now))
            counts["refunded"] += 1
    db.flush()
    return counts


def run_sync(database: Any, now: datetime) -> dict[str, int]:
    with database.session_factory() as db:
        result = sync_redemptions(db, now)
        db.commit()
    return result


# --- staff routes ---------------------------------------------------------------------------------------------------


class Eligible(BaseModel):
    model_config = ConfigDict(extra="forbid")
    products: Annotated[list[Literal["instant", "regular"]], Field(min_length=1, max_length=2)] | None = None
    services: Annotated[list[Annotated[str, StringConstraints(max_length=100)]], Field(max_length=20)] | None = None
    pincodes: Annotated[list[Pincode], Field(max_length=200)] | None = None


class CouponBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Code
    discount_type: Literal["percent", "fixed"]
    value: Annotated[int, Field(ge=1, strict=True)]
    eligible: Eligible = Eligible()
    valid_from: AwareDatetime
    valid_to: AwareDatetime
    per_person_limit: Annotated[int, Field(ge=1, le=100, strict=True)]
    total_budget_minor: Annotated[int, Field(ge=1, strict=True)]
    min_order_minor: Annotated[int, Field(ge=0, strict=True)] = 0
    campaign_id: Annotated[str, StringConstraints(max_length=40)] | None = None


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _refuse(ErrorCode.FORBIDDEN, message, "department_scope", department=DEPARTMENT)


def _viewer(actor: StaffActor) -> bool:
    return R.MK in actor.roles or heads(actor, DEPARTMENT) or bool(actor.roles & {R.FO, R.FA, R.AU})


def _log(db: Session, kind: str, actor: StaffActor, subject: str, now: datetime, **extra: Any) -> None:
    audit(db, kind=kind, actor=actor.subject, subject=subject, now=now,
          roles=tuple(sorted(r.value for r in actor.roles)), department=DEPARTMENT, **extra)


def _view(c: MarketingCoupon) -> dict[str, Any]:
    return {"id": c.id, "code": c.code, "discount_type": c.discount_type, "value": c.value, "eligible": c.eligible,
            "valid_from": _iso(c.valid_from), "valid_to": _iso(c.valid_to), "per_person_limit": c.per_person_limit,
            "total_budget_minor": c.total_budget_minor, "min_order_minor": c.min_order_minor,
            "spent_minor": c.spent_minor, "campaign_id": c.campaign_id, "status": c.status,
            "proposed_by": c.proposed_by, "offer_decided_by": c.offer_decided_by,
            "offer_decided_at": _iso(c.offer_decided_at), "budget_decided_by": c.budget_decided_by,
            "budget_decided_at": _iso(c.budget_decided_at), "decision_reason": c.decision_reason,
            "stopped_by": c.stopped_by, "stopped_at": _iso(c.stopped_at), "stop_reason": c.stop_reason,
            "version": c.version, "created_at": _iso(c.created_at)}


def _coupon(db: Session, coupon_id: str) -> MarketingCoupon:
    row = db.get(MarketingCoupon, coupon_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such coupon.", "coupon_not_found")
    return row


def _cas(db: Session, row: MarketingCoupon, now: datetime, expected: set[str], **values: Any) -> None:
    done = db.execute(update(MarketingCoupon).where(
        MarketingCoupon.id == row.id, MarketingCoupon.version == row.version,
        MarketingCoupon.status.in_(expected)).values(**values, version=row.version + 1, updated_at=now)).rowcount
    if done != 1:
        raise _refuse(ErrorCode.CONFLICT, "This coupon changed; reload.", "state_changed")
    db.refresh(row)


@router.post("/coupons", status_code=201)
def propose_coupon(body: CouponBody, key: IdempotencyKey, actor: AnyStaff, db: DbSession, now: Now,
                   response: Response) -> dict[str, Any]:
    """E-360 (MK): 201 `{id: "cp-...", status: "proposed", ...}`; 409 `code_exists`; 422 `window_invalid`,
    `product_not_enabled` (Regular checkout has no coupon path yet), `campaign_unknown`."""
    _need(R.MK in actor.roles, "Only Marketing (MK) proposes coupons.")
    if body.valid_to <= body.valid_from:
        raise _refuse(ErrorCode.VALIDATION, "The end must be after the start.", "window_invalid")
    if body.discount_type == "percent" and body.value > 100:
        raise _refuse(ErrorCode.VALIDATION, "A percentage is at most 100.", "value_invalid")
    if body.eligible.products and "instant" not in body.eligible.products:
        raise _refuse(ErrorCode.VALIDATION, "Coupons apply to Instant bookings only for now.", "product_not_enabled")
    if body.campaign_id is not None:
        from app.marketing.campaign_models import MarketingCampaign

        if db.get(MarketingCampaign, body.campaign_id) is None:
            raise _refuse(ErrorCode.VALIDATION, "No such campaign.", "campaign_unknown")

    def produce() -> tuple[int, Any]:
        if db.scalar(select(MarketingCoupon.id).where(MarketingCoupon.code == body.code)) is not None:
            raise _refuse(ErrorCode.CONFLICT, "This code already exists.", "code_exists")
        row = MarketingCoupon(id=f"cp-{uuid4().hex[:16]}", code=body.code, discount_type=body.discount_type,
                              value=body.value, eligible=body.eligible.model_dump(exclude_none=True),
                              valid_from=body.valid_from, valid_to=body.valid_to,
                              per_person_limit=body.per_person_limit, total_budget_minor=body.total_budget_minor,
                              min_order_minor=body.min_order_minor, spent_minor=0, campaign_id=body.campaign_id,
                              status=CS.PROPOSED.value, proposed_by=actor.subject, version=1, created_at=now,
                              updated_at=now)
        db.add(row)
        db.flush()
        _log(db, "coupon.proposed", actor, row.id, now, after={"code": row.code, "type": row.discount_type,
                                                               "value": row.value,
                                                               "budget_minor": row.total_budget_minor})
        return 201, _view(row)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="marketing.coupon", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["coupon_offer", "coupon_budget"]
    decision: Literal["approve", "reject"]
    reason_code: ReasonCode | None = None


@router.post("/coupons/{coupon_id}/decision")
def decide_coupon(coupon_id: str, body: DecisionBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-361: `coupon_offer` by the head of D8, `coupon_budget` by FA; neither the proposer and not the person who
    took the other decision (409 `separation_of_duties`); each once (409 `already_decided`). `live` after both
    approvals; a rejection (reason required) rejects the coupon."""
    offer = body.kind == "coupon_offer"
    _need(heads(actor, DEPARTMENT) if offer else R.FA in actor.roles,
          "The offer is approved by the head of D8, the budget by Finance (FA).")
    row = _coupon(db, coupon_id)
    other = row.budget_decided_by if offer else row.offer_decided_by
    if actor.subject in (row.proposed_by, other):
        raise _refuse(ErrorCode.CONFLICT, "Two different people approve, never the proposer.", "separation_of_duties")
    if row.status != CS.PROPOSED.value or (row.offer_decided_by if offer else row.budget_decided_by) is not None:
        raise _refuse(ErrorCode.CONFLICT, "This decision was already taken.", "already_decided")
    if body.decision == "reject" and body.reason_code is None:
        raise _refuse(ErrorCode.VALIDATION, "A rejection needs a reason code.", "reason_required")
    values: dict[str, Any] = ({"offer_decided_by": actor.subject, "offer_decided_at": now} if offer
                              else {"budget_decided_by": actor.subject, "budget_decided_at": now})
    if body.decision == "reject":
        values.update(status=CS.REJECTED.value, decision_reason=body.reason_code)
    elif other is not None:
        values["status"] = CS.LIVE.value
    with _refusals_roll_back(db):
        _cas(db, row, now, {CS.PROPOSED.value}, **values)
        _log(db, f"coupon.{body.kind}_{body.decision}d", actor, row.id, now, reason_code=body.reason_code,
             after={"status": row.status})
    return _view(row)


class StopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode


@router.post("/coupons/{coupon_id}/stop")
def stop_coupon(coupon_id: str, body: StopBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-364 (MK, DH(D8)): no new reservation; existing ones keep their discount."""
    _need(R.MK in actor.roles or heads(actor, DEPARTMENT), "Marketing (MK) or the head of D8 stops coupons.")
    row = _coupon(db, coupon_id)
    with _refusals_roll_back(db):
        _cas(db, row, now, {CS.PROPOSED.value, CS.LIVE.value}, status=CS.STOPPED.value, stopped_by=actor.subject,
             stopped_at=now, stop_reason=body.reason_code)
        _log(db, "coupon.stopped", actor, row.id, now, reason_code=body.reason_code)
    return _view(row)


@router.get("/coupons")
def list_coupons(actor: AnyStaff, db: DbSession,
                 status: Literal["proposed", "live", "rejected", "stopped"] | None = None) -> dict[str, Any]:
    _need(_viewer(actor), "Marketing, the head of D8, Finance and AU see coupons.")
    query = select(MarketingCoupon)
    if status is not None:
        query = query.where(MarketingCoupon.status == status)
    return {"items": [_view(c) for c in db.scalars(query.order_by(MarketingCoupon.created_at.desc(),
                                                                  MarketingCoupon.id))]}


def _masked(name: str | None) -> str:
    parts = (name or "").split()
    return (parts[0] if parts else "Customer") + (f" {parts[-1][0]}." if len(parts) > 1 else "")


@router.get("/coupons/{coupon_id}/redemptions")
def coupon_redemptions(coupon_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """E-364: `{items[{job_id, customer (masked), discount_minor, status, cancel_reason, created_at}], totals}`."""
    _need(_viewer(actor), "Marketing, the head of D8, Finance and AU see coupons.")
    row = _coupon(db, coupon_id)
    sync_redemptions(db, now)
    reds = list(db.scalars(select(CouponRedemption).where(CouponRedemption.coupon_id == row.id)
                           .order_by(CouponRedemption.id)))
    names = dict(db.execute(select(Customer.id, Customer.name).where(
        Customer.id.in_({r.customer_id for r in reds}))).all()) if reds else {}
    totals = {s: sum(r.discount_minor for r in reds if r.status == s) for s in ("reserved", "redeemed", "cancelled")}
    return {"coupon_id": row.id, "spent_minor": row.spent_minor, "totals_minor": totals,
            "items": [{"job_id": r.job_id, "customer": _masked(names.get(r.customer_id)),
                       "discount_minor": r.discount_minor, "status": r.status, "cancel_reason": r.cancel_reason,
                       "created_at": _iso(r.created_at)} for r in reds]}


# --- customer: validate (E-362) ---------------------------------------------------------------------------------------


class JobDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=100)]
    package_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    quantity: Annotated[int, Field(ge=1, strict=True)] = 1
    pincode: Pincode | None = None
    timing: Literal["asap", "scheduled"] = "asap"


class ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    job_draft: JobDraft


def _draft_total(db: Any, settings: Any, draft: JobDraft) -> tuple[int, str] | None:
    from app.eligibility.service import service_id_for
    from app.packages.catalog import current_version
    from app.instant_settings import service as instant_settings
    from app.pricing import price_book

    if not settings.instant_pricing_enabled:
        return None
    service_id = service_id_for(draft.service_id)
    version = current_version(draft.package_id)
    if version is None or version.service_id != service_id or not version.active:
        return None
    if draft.quantity > version.maximum_quantity:
        return None
    entry = instant_settings.price_for(db, version.package_id, version.version)
    if entry is None:
        return None
    return price_book.quote(entry, draft.quantity, settings.instant_gst_rate_bps).total_minor, service_id


@customer_router.post("/validate")
def validate_coupon(body: ValidateBody, customer: CurrentCustomer, db: DbSession, now: Now,
                    request: Request) -> dict[str, Any]:
    """E-362: valid -> `{valid: true, discount_minor, total_after_discount_minor, advance_minor}`; otherwise
    `{valid: false, reason: "not_applicable"}` (C3: one reason for everything). 429 `rate_limited` after
    COUPON_ATTEMPTS_PER_HOUR attempts in the last hour (valid or not). Never lists codes."""
    from app.pricing.price_book import split_minor

    settings = request.app.state.settings
    recent = db.scalar(select(func.count()).select_from(CouponAttempt).where(
        CouponAttempt.customer_id == customer.id, CouponAttempt.created_at >= now - timedelta(hours=1))) or 0
    if recent >= settings.coupon_attempts_per_hour:
        raise _refuse(ErrorCode.RATE_LIMITED, "Too many coupon attempts; try again later.", "rate_limited")
    found = None
    draft = _draft_total(db, settings, body.job_draft)
    if draft is not None:
        total, service_id = draft
        found = evaluate(db, customer.id, body.code, total_minor=total, service_id=service_id,
                         package_id=body.job_draft.package_id, pincode=body.job_draft.pincode, now=now,
                         floor_minor=min_payable(settings))
    db.add(CouponAttempt(customer_id=customer.id, code_sha256=code_hash(body.code), valid=found is not None,
                         created_at=now))
    db.flush()
    if found is None:
        return {"valid": False, "reason": NOT_APPLICABLE}
    _, discount = found
    after = total - discount
    return {"valid": True, "discount_minor": discount, "total_after_discount_minor": after,
            "advance_minor": split_minor(after)[0]}


def coupons_for_campaign(db: Session, campaign_id: str) -> tuple[int, int]:
    """E-355: (redemptions reserved or redeemed, cost = discounts of redeemed ones) of the campaign's coupons."""
    rows = list(db.scalars(select(CouponRedemption).join(
        MarketingCoupon, MarketingCoupon.id == CouponRedemption.coupon_id).where(
        MarketingCoupon.campaign_id == campaign_id)))
    return (sum(1 for r in rows if r.status in ("reserved", "redeemed")),
            sum(r.discount_minor for r in rows if r.status == "redeemed"))


__all__ = ["apply_to_new_job", "reserve", "sync_redemptions", "run_sync", "router", "customer_router",
           "coupons_for_campaign", "min_payable", "not_applicable"]
