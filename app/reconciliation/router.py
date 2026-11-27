"""S1-T5 (PROPOSED contract R1 section 5): reconciliation routes. Mounted only while RECONCILIATION_ENABLED, staff realm.

    POST /operations/reconciliation/runs                       {business_date, scope, rerun?}, Idempotency-Key  E-157 FO
    GET  /operations/reconciliation/runs?scope=&from=&to=&limit=&offset=                                    E-158
    GET  /operations/reconciliation/runs/{run_id}                                                            E-158
    GET  /operations/reconciliation/runs/{run_id}/gaps?kind=&status=&limit=&offset=                          E-158
         (E-158 readers: FO, FA, SA, AU; DH head of D7)
    POST /operations/reconciliation/gaps/{gap_id}/explain      {reason_code, note?}                          E-159 FO

No money moves here; a correction goes through E-95 (two-person)."""

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.reconciliation import service
from app.reconciliation.models import GapKind, ReconciliationGap, ReconciliationRun
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
Scope = Literal["instant", "tolet", "subscription", "all"]

router = APIRouter(prefix="/operations/reconciliation", tags=["operations"])
FinanceOfficer = Annotated[StaffActor, Depends(require_staff_role(R.FO))]
Reader = Annotated[StaffActor, Depends(require_staff_role(R.FO, R.FA, R.SA, R.AU, R.DH))]


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def _read_scope(actor: StaffActor) -> None:
    if actor.roles & {R.FO, R.FA, R.SA, R.AU}:
        return
    if not acts_as_head_of(actor, Department.D7):
        raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                       details={"reason": "department_scope", "department": "D7"})


def _run_view(row: ReconciliationRun, db: Any) -> dict[str, Any]:
    view = {"id": row.id, "status": row.status, "business_date": row.business_date, "scope": row.scope,
            "generation": row.generation, "source": row.source, "created_by": row.created_by,
            "created_at": service._aware(row.created_at).isoformat(),
            "counts": {"provider_rows": row.provider_rows, "ledger_rows": row.ledger_rows, "matched": row.matched,
                       "gaps": row.gaps}}
    if row.scope in ("instant", "all"):  # C2: the coupon_discount of the day (additive field)
        view["coupon_discount"] = service.coupon_discounts(db, date.fromisoformat(row.business_date))
    return view


def _gap_view(gap: ReconciliationGap) -> dict[str, Any]:
    return {"gap_id": gap.id, "run_id": gap.run_id, "kind": gap.kind, "scope": gap.scope,
            "payment_ref": gap.payment_ref, "job_or_order_ref": gap.job_or_order_ref,
            "provider_amount_minor": gap.provider_amount_minor, "ledger_amount_minor": gap.ledger_amount_minor,
            "status": gap.status, "reason_code": gap.reason_code, "explained_by": gap.explained_by,
            "explained_at": service._aware(gap.explained_at).isoformat() if gap.explained_at else None}


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: date
    scope: Scope
    rerun: bool = False


@router.post("/runs", status_code=201)
def start_run(body: RunBody, key: IdempotencyKey, request: Request, actor: FinanceOfficer, db: DbSession, now: Now,
              response: Response) -> dict[str, Any]:
    """E-157: 201 a new run; 200 the existing run of that date and scope (no `rerun`); 422 `day_not_ended`; 503
    `reconciliation_source_not_configured`."""
    source = getattr(request.app.state, "reconciliation_source", None)
    if source is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "No reconciliation source is configured.",
                       details={"reason": "reconciliation_source_not_configured"})

    def produce() -> tuple[int, Any]:
        row, created = service.run(db, source, business_date=body.business_date, scope=body.scope, rerun=body.rerun,
                                   actor=actor.subject, roles=_roles(actor), now=now)
        return (201 if created else 200), _run_view(row, db)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="reconciliation.run", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@router.get("/runs")
def list_runs(actor: Reader, db: DbSession, scope: Scope | None = None,
              from_: Annotated[date | None, Query(alias="from")] = None,
              to: Annotated[date | None, Query()] = None,
              limit: Annotated[int, Query(ge=1, le=100)] = 50,
              offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _read_scope(actor)
    query = select(ReconciliationRun)
    if scope is not None:
        query = query.where(ReconciliationRun.scope == scope)
    if from_ is not None:
        query = query.where(ReconciliationRun.business_date >= from_.isoformat())
    if to is not None:
        query = query.where(ReconciliationRun.business_date <= to.isoformat())
    rows = list(db.scalars(query.order_by(ReconciliationRun.seq.desc()).offset(offset).limit(limit + 1)))
    return {"items": [_run_view(r, db) for r in rows[:limit]], "limit": limit, "offset": offset,
            "has_more": len(rows) > limit}


def _load_run(db: Any, run_id: str) -> ReconciliationRun:
    row = db.get(ReconciliationRun, run_id)
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Run not found.", details={"reason": "run_not_found"})
    return row


@router.get("/runs/{run_id}")
def get_run(run_id: str, actor: Reader, db: DbSession) -> dict[str, Any]:
    _read_scope(actor)
    return _run_view(_load_run(db, run_id), db)


@router.get("/runs/{run_id}/gaps")
def list_gaps(run_id: str, actor: Reader, db: DbSession, kind: GapKind | None = None,
              status: Literal["open", "explained"] | None = None,
              limit: Annotated[int, Query(ge=1, le=100)] = 50,
              offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _read_scope(actor)
    _load_run(db, run_id)
    query = select(ReconciliationGap).where(ReconciliationGap.run_id == run_id)
    if kind is not None:
        query = query.where(ReconciliationGap.kind == kind.value)
    if status is not None:
        query = query.where(ReconciliationGap.status == status)
    rows = list(db.scalars(query.order_by(ReconciliationGap.created_at, ReconciliationGap.id)
                           .offset(offset).limit(limit + 1)))
    return {"items": [_gap_view(g) for g in rows[:limit]], "limit": limit, "offset": offset,
            "has_more": len(rows) > limit}


class ExplainBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode
    note: Annotated[str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] = None


@router.post("/gaps/{gap_id}/explain")
def explain_gap(gap_id: str, body: ExplainBody, actor: FinanceOfficer, db: DbSession, now: Now) -> dict[str, Any]:
    """E-159: 404 `gap_not_found`; 409 `gap_already_explained`; 422 `note_required` (reason `other`)."""
    if body.reason_code == "other" and not body.note:
        raise ApiError(ErrorCode.VALIDATION, "A note is required for the reason `other`.",
                       details={"reason": "note_required"})
    gap = service.explain(db, gap_id, reason_code=body.reason_code, note=body.note, actor=actor.subject,
                          roles=_roles(actor), now=now)
    return _gap_view(gap)
