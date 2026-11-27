"""T-M2: E-93 "Assign directly" (contract S6/S13; handover 10G decision: the job becomes `assigned`, awaiting the partner's
acceptance, via the new transition from `ready_for_dispatch`).

    POST /operations/jobs/{job_id}/assign    {"worker_id", "reason_code", "note"?}    Idempotency-Key

Staff only (IO, or the head of Instant Services Operations D4). The partner must be an eligible, available candidate with
capacity (the same rules as an offer); nothing is written on a refusal. The partner then accepts with
`POST /worker/jobs/{id}/accept` (the pre-assigned path), or staff release the job back to the queue."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.dispatch.service import DispatchService
from app.idempotency.service import run_once
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
AssignActor = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH))]

router = APIRouter(prefix="/operations/jobs", tags=["operations"])


class AssignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    reason_code: Code
    note: Note | None = None


@router.post("/{job_id}/assign", status_code=201)
def assign_directly(job_id: str, body: AssignBody, key: IdempotencyKey, actor: AssignActor, db: DbSession, now: Now,
                    response: Response, request: Request) -> dict[str, Any]:
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO}))  # a DH acts for their own department only

    def produce() -> tuple[int, Any]:
        reason = f"{body.reason_code}: {body.note}" if body.note else body.reason_code
        job, candidate = DispatchService.from_settings(db, now, request.app.state.settings).assign_directly(job_id, body.worker_id, requested_by=actor.subject,
                                                           reason_code=reason)
        return 201, {"job_id": job.id, "status": job.status, "worker_id": candidate.worker_id,
                     "awaiting_acceptance": True, "assigned_by": actor.subject, "reason_code": reason,
                     "assigned_at": _iso(now)}

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope=f"jobs.assign.{job_id}", actor=actor.subject, key=key,
                                           body=body.model_dump(mode="json"), now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


def _iso(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
