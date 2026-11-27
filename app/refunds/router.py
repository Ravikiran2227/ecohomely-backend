"""T-M3 (contract E-95, E-96, X4): two-person refunds through the P4 staff roles. The manual refund route
(`POST /operations/payments/{id}/refunds`) stays for the earlier Operations role; the contract's path is this one.

    POST /operations/payments/{payment_id}/refund-requests   E-95  CS, QR, DH (request), FO (prepare); Idempotency-Key
    GET  /operations/refund-requests?status=&limit=&offset=       CS, QR, DH, FO, FA, AU, SA
    POST /operations/refund-requests/{id}/decision                FA, DH(D7): a DIFFERENT person; approval refunds (E-96)

Nothing is paid by a request. 409 `separation_of_duties` (the requester decides), `already_decided`,
`refund_exceeds_refundable`, `payment_not_captured`. Every step is audited. (The contract's generic E-120/E-121 answer only
`pincode_status`; like the staff-role and payout items, refund items have their own decision route: CR-T14.)"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import func, select

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.idempotency.service import run_once
from app.payments import service as payments
from app.payments.models import RefundReason
from app.refunds import service
from app.refunds.models import RefundRequest, RequestState
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/operations", tags=["operations"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Requester = Annotated[StaffActor, Depends(require_staff_role(R.CS, R.QR, R.DH, R.FO))]
Reader = Annotated[StaffActor, Depends(require_staff_role(R.CS, R.QR, R.DH, R.FO, R.FA, R.AU, R.SA))]
Approver = Annotated[StaffActor, Depends(require_staff_role(R.FA, R.DH))]


def _iso(value: datetime | None) -> str | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def item(r: RefundRequest) -> dict[str, Any]:
    """The approval item (contract S16, kind `refund`)."""
    return {"id": r.id, "kind": "refund", "subject": f"refund {r.amount_minor} on payment {r.payment_id}",
            "payment_id": r.payment_id, "job_id": r.job_id, "amount_minor": r.amount_minor, "reason_code": r.reason,
            "note": r.note, "status": r.state, "proposed_by": r.requested_by, "proposed_at": _iso(r.requested_at),
            "decided_by": r.decided_by, "decided_at": _iso(r.decided_at), "decision_note": r.decision_note,
            "refund_id": r.refund_id}


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_minor: int
    reason: RefundReason
    note: Note | None = None


def _role(actor: StaffActor) -> str:
    for preferred in (R.CS, R.QR, R.FO, R.DH):
        if preferred in actor.roles:
            return preferred.value
    return sorted(r.value for r in actor.roles)[0]


@router.post("/payments/{payment_id}/refund-requests", status_code=201)
def request_refund(payment_id: str, body: RequestBody, key: IdempotencyKey, actor: Requester, db: DbSession, now: Now,
                   response: Response) -> dict[str, Any]:
    if body.amount_minor < 1:
        raise ApiError(ErrorCode.VALIDATION, "The amount must be positive.", details={"reason": "amount_invalid"})

    def produce() -> tuple[int, Any]:
        created = service.create_request(db, payment_id, body.amount_minor, body.reason, body.note, actor.subject,
                                         _role(actor), now)
        audit(db, kind="refund.requested", actor=actor.subject, subject=f"payment:{payment_id}", now=now,
              roles=actor.roles, department=Department.D7.value, reason_code=body.reason.value,
              after={"request_id": created.id, "amount_minor": created.amount_minor})
        return 201, item(created)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"refund.request.{payment_id}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@router.get("/refund-requests")
def list_requests(actor: Reader, db: DbSession, status: RequestState | None = None,
                  limit: Annotated[int, Query(ge=1, le=100)] = 20,
                  offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    query = select(RefundRequest)
    if status is not None:
        query = query.where(RefundRequest.state == status.value)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(RefundRequest.requested_at.desc(), RefundRequest.id).limit(limit).offset(offset))
    return {"items": [item(r) for r in rows], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason_code: Note | None = None


@router.post("/refund-requests/{request_id}/decision")
def decide_request(request_id: str, body: DecisionBody, request: Request, actor: Approver, db: DbSession,
                   now: Now) -> dict[str, Any]:
    ensure_head_of(actor, Department.D7, unless=frozenset({R.FA}))
    provider = getattr(request.app.state, "payment_provider", None)
    approve = body.decision == "approve"
    try:
        decided = service.decide(db, request_id, approve=approve, actor_id=actor.subject, note=body.reason_code,
                                 now=now, provider=provider)
        audit(db, kind="approval.decided", actor=actor.subject, subject=f"refund:{request_id}", now=now,
              roles=actor.roles, department=Department.D7.value, reason_code=body.reason_code,
              before={"state": "pending"}, after={"state": decided.state, "refund_id": decided.refund_id})
    except ApiError as exc:
        db.rollback()  # a refused decision writes nothing ...
        if isinstance(exc.details, dict) and exc.details.get("reason") == "separation_of_duties":
            # ... except the audit of the refused attempt (E2E X4): who tried to approve their own request
            audit(db, kind="approval.refused", actor=actor.subject, subject=f"refund:{request_id}", now=now,
                  roles=actor.roles, department=Department.D7.value, reason_code="separation_of_duties")
            db.commit()
        raise
    return item(decided)
