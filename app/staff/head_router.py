"""T2-M3: department-head assignment API (two-person, audited). NEW / RECONSTRUCTED paths (contract E-120/E-121 list
the approval kind `staff_role` for SA; the proposal route is not in the contract yet: CR-T2-9).

    POST /api/v1/operations/staff/{staff_id}/department-head-proposals    SA: propose assign / remove
    GET  /api/v1/operations/staff/department-head-proposals?status=        SA, AU: the `staff_role` approval items
    POST /api/v1/operations/staff/department-head-proposals/{id}/decision  SA, a different person: approve / reject

Errors (`details.reason`): 403 `role_required`; 404 `staff_unknown`, `approval_unknown`; 409 `separation_of_duties`,
`proposal_pending`, `already_decided`, `state_changed`, `no_change`, `dh_role_required`, `staff_inactive`;
422 `note_required` (reject without a reason) and body validation."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, StringConstraints

from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.staff import head_approvals
from app.staff.models import Department, HeadAction, ProposalState
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
StaffId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
SuperAdmin = Annotated[StaffActor, Depends(require_staff_role(R.SA))]
Viewer = Annotated[StaffActor, Depends(require_staff_role(R.SA, R.AU))]

router = APIRouter(prefix="/operations/staff", tags=["staff administration"])


class ProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    department: Department
    action: HeadAction
    reason_code: Reason


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason_code: Reason | None = None


def _roles(actor: StaffActor) -> frozenset[str]:
    return frozenset(r.value for r in actor.roles)


@router.post("/{staff_id}/department-head-proposals", status_code=201)
def propose(staff_id: StaffId, body: ProposalBody, actor: SuperAdmin, db: DbSession, now: Now) -> dict[str, Any]:
    proposal = head_approvals.propose(db, actor=actor.subject, actor_roles=_roles(actor), staff_id=staff_id,
                                      department=body.department, action=body.action, reason_code=body.reason_code,
                                      now=now)
    return head_approvals.approval_item(proposal)


@router.get("/department-head-proposals")
def list_proposals(db: DbSession, _: Viewer, status: ProposalState | None = None,
                   limit: Annotated[int, Query(ge=1, le=100)] = 20,
                   offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    return head_approvals.list_proposals(db, state=status, limit=limit, offset=offset)


@router.post("/department-head-proposals/{item}/decision")
def decide(item: Annotated[str, StringConstraints(max_length=32)], body: DecisionBody, actor: SuperAdmin,
           db: DbSession, now: Now) -> dict[str, Any]:
    proposal = head_approvals.decide(db, item=item, actor=actor.subject, actor_roles=_roles(actor),
                                     approve=body.decision == "approve", reason_code=body.reason_code, now=now)
    return head_approvals.approval_item(proposal)
