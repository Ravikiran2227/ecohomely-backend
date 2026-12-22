"""T-M1a: service-area routes (contract MVP_API_CONTRACT.md S3, E-30 to E-35, and the `pincode_status` part of
the approvals E-120/E-121). NEW / RECONSTRUCTED; the paths are the contract's.

    GET  /service-areas/pincodes/{pincode}?model=      E-30  public, rate limited
    POST /customer/waitlist                            E-31  customer, Idempotency-Key
    GET  /operations/service-areas                     E-33  P4 row 17 roles
    POST /operations/service-areas/{pincode}/status-proposals   E-34  IO, BO, DH (row 18), Idempotency-Key
    POST /operations/service-areas/{pincode}/suspend   E-35  DH, SA, OC (row 20), Idempotency-Key
    GET  /operations/approvals                         E-120 DH, SA (row 19)
    POST /operations/approvals/{id}/decision           E-121 DH, SA, approver != proposer

Every mutating handler rolls its transaction back explicitly when it refuses a request, so a refusal never
leaves a partial write (`_refusals_roll_back`). Contract error reasons are in `details.reason`."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.core.rate_limit import FixedWindowLimiter, client_key
from app.customers.identity import CurrentCustomer
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.service_area import booking, status
from app.service_area.status_models import (
    AreaStatus, ChangeKind, ChangeState, Product, ServiceAreaStatusChange,
)
from app.service_area.table import CITY_ID
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
ModelName = Literal["instant", "regular"]
APPROVAL_KIND = "pincode_status"

# P4 matrix section 11: row 17 view, row 18 propose, row 19 approve, row 20 emergency suspend.
VIEW_ROLES = (R.CS, R.CM, R.PM, R.BO, R.IO, R.VO, R.DH, R.PA, R.SA, R.AU, R.OC)
PROPOSE_ROLES = (R.IO, R.BO, R.DH)
APPROVE_ROLES = (R.DH, R.SA)
SUSPEND_ROLES = (R.DH, R.SA, R.OC)

ViewActor = Annotated[StaffActor, Depends(require_staff_role(*VIEW_ROLES))]
ProposeActor = Annotated[StaffActor, Depends(require_staff_role(*PROPOSE_ROLES))]
ApproveActor = Annotated[StaffActor, Depends(require_staff_role(*APPROVE_ROLES))]
SuspendActor = Annotated[StaffActor, Depends(require_staff_role(*SUSPEND_ROLES))]

public_router = APIRouter(prefix="/service-areas", tags=["service areas"])
customer_router = APIRouter(prefix="/customer", tags=["customer"])
operations_router = APIRouter(prefix="/operations", tags=["operations"])


@contextmanager
def _refusals_roll_back(db: Session) -> Iterator[None]:
    """A refused request (any ApiError) undoes everything it wrote so far, explicitly, before the error
    reaches the client; the request session would roll back on the exception too (`get_db`), this makes the
    rule visible and testable."""
    try:
        yield
    except ApiError:
        db.rollback()
        raise


def department_of(model: str) -> Department:
    """The department that owns pincode status decisions for a model: Instant -> D4 (Instant Services Operations),
    Regular -> D3 (Booking & Service Operations)."""
    return Department.D4 if model == Product.INSTANT.value else Department.D3


def _ensure_own_department(actor: StaffActor, model: str, *, unless: frozenset[R]) -> None:
    """A department head acts only for their own department (OPEN-T2-5): D4 for Instant, D3 for Regular. The roles in
    `unless` (the other roles the route allows) are not department heads and pass."""
    ensure_head_of(actor, department_of(model), unless=unless)


def _contract_error(exc: ApiError) -> ApiError:
    """The status engine's reasons in the contract's words (E-34, E-35, E-121)."""
    reason = (exc.details or {}).get("reason") if isinstance(exc.details, dict) else None
    mapping = {"same_person": (ErrorCode.CONFLICT, "separation_of_duties"),
               "instant_promotion_blocked": (ErrorCode.CONFLICT, "blocked_pending_owner"),
               "change_not_pending": (ErrorCode.CONFLICT, "already_decided"),
               "change_not_unconfirmed": (ErrorCode.CONFLICT, "already_decided"),
               "status_changed_since_proposal": (ErrorCode.CONFLICT, "state_changed")}
    if reason in mapping:
        code, new = mapping[reason]
        return ApiError(code, exc.message, details={"reason": new})
    return exc


def _guard(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except ApiError as exc:
        raise _contract_error(exc) from None


def _iso(value: datetime | None) -> str | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def approval_item(change: ServiceAreaStatusChange) -> dict[str, Any]:
    """The approval item (contract S16, kind `pincode_status`)."""
    return {"id": f"ps-{change.id}", "kind": APPROVAL_KIND, "subject": f"{change.pincode} {change.product}",
            "pincode": change.pincode, "model": change.product, "change_kind": change.kind,
            "from_status": change.from_status, "to_status": change.to_status, "daily_cap": change.daily_cap,
            "proposed_by": change.proposed_by, "proposed_at": _iso(change.proposed_at), "amount_minor": None,
            "reason_code": change.reason, "status": change.state, "decided_by": change.decided_by,
            "decided_at": _iso(change.decided_at), "confirm_by": _iso(change.confirm_by),
            "escalated_at": _iso(change.escalated_at), "owner_confirmation_ref": change.owner_confirmation_ref}


def _reason(code: str, note: str | None) -> str:
    return f"{code}: {note}" if note else code


# --- E-30 public pincode check ----------------------------------------------------------------------------------


@public_router.get("/pincodes/{pincode}")
def check_pincode(pincode: str, request: Request, db: DbSession, now: Now,
                  model: ModelName = Query("instant")) -> dict[str, Any]:
    settings = request.app.state.settings
    limiter = getattr(request.app.state, "pincode_limiter", None)
    if limiter is None:
        limiter = request.app.state.pincode_limiter = FixedWindowLimiter(
            settings.service_area_public_rate_limit_per_minute)
    limiter.check(client_key(request.client.host if request.client else None), now)
    return booking.pincode_view(db, pincode, Product(model), now, settings.service_area_pilot_daily_cap_default)


# --- E-31 waitlist ------------------------------------------------------------------------------------------------


class Consent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Code
    purpose: Code
    text_version: Code


class WaitlistBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pincode: str
    model: ModelName = "instant"
    consent: Consent


@customer_router.post("/waitlist", status_code=201)
def join_waitlist(body: WaitlistBody, key: IdempotencyKey, customer: CurrentCustomer, db: DbSession, now: Now,
                  response: Response) -> dict[str, Any]:
    def produce() -> tuple[int, Any]:
        entry = booking.join_waitlist(db, pincode=body.pincode, product=Product(body.model), customer_id=customer.id,
                                      channel=body.consent.channel, purpose=body.consent.purpose,
                                      text_version=body.consent.text_version, now=now)
        return 201, {"waitlist_id": entry.id, "pincode": entry.pincode, "created_at": _iso(entry.created_at)}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="customer.waitlist", actor=customer.id, key=key,
                                           body=body.model_dump(), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


# --- E-33 list, E-34 proposal, E-35 suspension ---------------------------------------------------------------------


@operations_router.get("/service-areas")
def list_service_areas(request: Request, db: DbSession, now: Now, _: ViewActor, zone: str | None = None,
                       model: ModelName | None = None,
                       status_filter: Annotated[AreaStatus | None, Query(alias="status")] = None) -> dict[str, Any]:
    items = booking.list_pincodes(db, zone=zone, product=Product(model) if model else None, status=status_filter,
                                  now=now, default_cap=request.app.state.settings.service_area_pilot_daily_cap_default)
    return {"items": items, "total": len(items)}


class ProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ModelName
    to_status: AreaStatus
    reason_code: Code
    note: Note | None = None
    daily_cap: Annotated[int, Field(ge=1, le=100000)] | None = None  # Pilot only


class AddPincodeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Owner decision: Visakhapatnam only (pincodes 530xxx and 531xxx).
    pincode: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^53[01][0-9]{3}$")]
    area_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    zone: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    reason_code: Code
    note: Note | None = None


@operations_router.post("/service-areas", status_code=201)
def add_pincode(body: AddPincodeBody, key: IdempotencyKey, actor: ProposeActor, db: DbSession, now: Now,
                response: Response) -> dict[str, Any]:
    """Lists a new pincode as not served. Going Pilot or Live stays a two-person change (E-34)."""
    _ensure_own_department(actor, Product.INSTANT.value, unless=frozenset({R.IO, R.BO}))

    def produce() -> tuple[int, Any]:
        row = _guard(lambda: status.add_pincode(
            db, body.pincode, city_id=CITY_ID, zone=body.zone, area_names=[body.area_name],
            reason=_reason(body.reason_code, body.note), actor=actor.subject, now=now))
        return 201, {"pincode": row.pincode, "zone": row.zone, "area_names": list(row.area_names),
                     "regular_status": row.regular_status, "instant_status": row.instant_status}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"service_area.add.{body.pincode}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


class SuspendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ModelName
    reason_code: Code
    note: Note | None = None


@operations_router.post("/service-areas/{pincode}/status-proposals", status_code=201)
def propose_status(pincode: str, body: ProposalBody, key: IdempotencyKey, actor: ProposeActor, db: DbSession,
                   now: Now, response: Response) -> dict[str, Any]:
    _ensure_own_department(actor, body.model, unless=frozenset({R.IO, R.BO}))
    pincode = booking.valid_pincode(pincode)

    def produce() -> tuple[int, Any]:
        change = _guard(lambda: status.propose_change(
            db, pincode, body.model, body.to_status, reason=_reason(body.reason_code, body.note),
            proposer=actor.subject, now=now, daily_cap=body.daily_cap))
        return 201, approval_item(change)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"service_area.propose.{pincode}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@operations_router.post("/service-areas/{pincode}/suspend", status_code=201)
def suspend(pincode: str, body: SuspendBody, key: IdempotencyKey, actor: SuspendActor, db: DbSession, now: Now,
            response: Response) -> dict[str, Any]:
    """Immediate suspension by one person (status -> not_served). It never auto-restores: a second person
    confirms it (E-121); after 24 hours without confirmation it stays suspended and escalates."""
    _ensure_own_department(actor, body.model, unless=frozenset({R.SA, R.OC}))
    pincode = booking.valid_pincode(pincode)

    def produce() -> tuple[int, Any]:
        change = _guard(lambda: status.emergency_suspend(
            db, pincode, body.model, reason=_reason(body.reason_code, body.note), actor=actor.subject, now=now))
        return 201, approval_item(change)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"service_area.suspend.{pincode}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


class UnblockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_confirmation_ref: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    reason_code: Code
    note: Note | None = None


@operations_router.post("/service-areas/{pincode}/unblock-proposals", status_code=201)
def propose_unblock(pincode: str, body: UnblockBody, key: IdempotencyKey, actor: ProposeActor, db: DbSession,
                    now: Now, response: Response) -> dict[str, Any]:
    """CR-T1: proposes lifting the Instant promotion block of a pincode the owner has not confirmed yet (531173,
    530011, 531019). The recorded owner confirmation (`owner_confirmation_ref`: where the owner confirmed it) is
    required; a DIFFERENT approver (DH or SA, E-121) must approve. The status itself does not change; promoting the
    pincode afterwards is its own two-person change (E-34)."""
    _ensure_own_department(actor, Product.INSTANT.value, unless=frozenset({R.IO, R.BO}))
    pincode = booking.valid_pincode(pincode)

    def produce() -> tuple[int, Any]:
        change = _guard(lambda: status.propose_unblock_instant(
            db, pincode, owner_confirmation_ref=body.owner_confirmation_ref,
            reason=_reason(body.reason_code, body.note), proposer=actor.subject, now=now))
        return 201, approval_item(change)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"service_area.unblock.{pincode}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


class ReblockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: Code
    note: Note | None = None


ReblockActor = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH))]


@operations_router.post("/service-areas/{pincode}/reblock-proposals", status_code=201)
def propose_reblock(pincode: str, body: ReblockBody, key: IdempotencyKey, actor: ReblockActor, db: DbSession,
                    now: Now, response: Response) -> dict[str, Any]:
    """S1-T6 (E-167): IO or DH(D4) proposes setting the Instant promotion block again; a DIFFERENT DH(D4) or SA approves
    (E-121). 409 `already_blocked`, `status_change_required` (Pilot/Live), `change_already_open`."""
    _ensure_own_department(actor, Product.INSTANT.value, unless=frozenset({R.IO}))
    pincode = booking.valid_pincode(pincode)

    def produce() -> tuple[int, Any]:
        change = _guard(lambda: status.propose_reblock_instant(
            db, pincode, reason=_reason(body.reason_code, body.note), proposer=actor.subject, now=now))
        return 201, approval_item(change)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"service_area.reblock.{pincode}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


# --- E-120 / E-121 approvals (kind pincode_status) -------------------------------------------------------------------


def _change_id(approval_id: str) -> int:
    prefix, _, number = approval_id.partition("-")
    if prefix != "ps" or not number.isdigit():
        raise ApiError(ErrorCode.NOT_FOUND, "Approval item not found.", details={"reason": "approval_unknown"})
    return int(number)


@operations_router.get("/approvals")
def list_approvals(db: DbSession, actor: ApproveActor, kind: str = APPROVAL_KIND,
                   status_filter: Annotated[ChangeState | None, Query(alias="status")] = None,
                   limit: Annotated[int, Query(ge=1, le=100)] = 20,
                   offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    if kind != APPROVAL_KIND:
        raise ApiError(ErrorCode.VALIDATION, "Only pincode_status approvals exist so far.",
                       details={"reason": "kind_unsupported"})
    query = select(ServiceAreaStatusChange).order_by(ServiceAreaStatusChange.id.desc())
    if status_filter is not None:
        query = query.where(ServiceAreaStatusChange.state == status_filter.value)
    rows = list(db.scalars(query))
    if R.SA not in actor.roles:  # a department head sees the approvals of the department(s) they head only
        rows = [c for c in rows if department_of(c.product) in actor.head_of]
    page = rows[offset:offset + limit]
    return {"items": [approval_item(c) for c in page], "limit": limit, "offset": offset, "total": len(rows),
            "has_more": offset + limit < len(rows)}


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason_code: Code | None = None


@operations_router.post("/approvals/{approval_id}/decision")
def decide(approval_id: str, body: DecisionBody, actor: ApproveActor, db: DbSession, now: Now) -> dict[str, Any]:
    """Approve or reject by a person other than the proposer. Approving a pending change applies it; approving
    an emergency suspension confirms it. A suspension cannot be rejected: returning it to its previous status is
    a separate two-person change (E-34) after it is confirmed."""
    change_id = _change_id(approval_id)
    with _refusals_roll_back(db):
        current = db.get(ServiceAreaStatusChange, change_id)
        if current is None:
            raise ApiError(ErrorCode.NOT_FOUND, "Approval item not found.", details={"reason": "approval_unknown"})
        _ensure_own_department(actor, current.product, unless=frozenset({R.SA}))
        if current.kind == ChangeKind.EMERGENCY_SUSPENSION.value:
            if body.decision == "reject":
                raise ApiError(ErrorCode.VALIDATION, "A suspension is confirmed, not rejected; to return the "
                               "pincode to its previous status confirm it and then propose the change.",
                               details={"reason": "suspension_cannot_be_rejected"})
            change = _guard(lambda: status.confirm_suspension(db, change_id, confirmer=actor.subject, now=now,
                                                              note=body.reason_code))
        elif body.decision == "approve":
            change = _guard(lambda: status.approve_change(db, change_id, approver=actor.subject, now=now,
                                                          note=body.reason_code))
        else:
            if not body.reason_code:
                raise ApiError(ErrorCode.VALIDATION, "A reason_code is required to reject.",
                               details={"reason": "note_required"})
            change = _guard(lambda: status.reject_change(db, change_id, decider=actor.subject,
                                                         note=body.reason_code, now=now))
        return approval_item(change)