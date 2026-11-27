"""T2-M3: two-person department-head assignment (P4 section 11A; contract E-120/E-121 kind `staff_role`).

An SA proposes that a staff member becomes (`assign`) or stops being (`remove`) the head of a department; a DIFFERENT
SA approves or rejects. Neither the proposer nor the approver may be the person concerned (nobody decides their own
privilege). Every step writes an audit event in the same transaction; approving applies the change in that
transaction too, after re-checking that it still makes sense (`state_changed` otherwise).

Preconditions (decision T2-21): the person exists and is active; `assign` needs the DH role already granted (a head
assignment without DH would do nothing) and the person not yet head; `remove` needs the person to be head now; one
open proposal per person and department. Item ids are `sr-<n>` (approval kind `staff_role`)."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.core.errors import ApiError, ErrorCode
from app.staff.models import (
    DepartmentHeadProposal, Department, HeadAction, ProposalState, StaffDepartmentAssignment, StaffMember, StaffRole,
    StaffRoleGrant,
)
from app.staff.service import assign_department

APPROVAL_KIND = "staff_role"
ID_PREFIX = "sr-"


def item_id(proposal: DepartmentHeadProposal) -> str:
    return f"{ID_PREFIX}{proposal.id}"


def parse_item_id(value: str) -> int:
    number = value[len(ID_PREFIX):] if value.startswith(ID_PREFIX) else ""
    if not number.isdigit() or len(number) > 18:
        raise ApiError(ErrorCode.NOT_FOUND, "Approval item not found.", details={"reason": "approval_unknown"})
    return int(number)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def approval_item(proposal: DepartmentHeadProposal) -> dict[str, Any]:
    """The approval item (contract E-120 shape, kind `staff_role`)."""
    return {"id": item_id(proposal), "kind": APPROVAL_KIND,
            "subject": f"staff:{proposal.staff_id} {proposal.action} head of {proposal.department}",
            "staff_id": proposal.staff_id, "department": proposal.department, "action": proposal.action,
            "proposed_by": proposal.proposed_by, "proposed_at": _iso(proposal.proposed_at), "amount_minor": None,
            "reason_code": proposal.reason_code, "status": proposal.state, "decided_by": proposal.decided_by,
            "decided_at": _iso(proposal.decided_at), "decision_note": proposal.decision_note}


def _conflict(reason: str, message: str) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason})


def _is_head(db: Session, staff_id: str, department: str) -> bool:
    return bool(db.scalar(select(StaffDepartmentAssignment.is_head).where(
        StaffDepartmentAssignment.staff_id == staff_id, StaffDepartmentAssignment.department == department)))


def _has_dh(db: Session, staff_id: str) -> bool:
    return db.scalar(select(StaffRoleGrant.id).where(StaffRoleGrant.staff_id == staff_id,
                                                     StaffRoleGrant.role == StaffRole.DH.value)) is not None


def _problem(db: Session, member: StaffMember | None, department: str, action: str) -> tuple[str, str] | None:
    """Why the change would not make sense now, or None."""
    if member is None:
        return "staff_unknown", "No such staff member."
    if not member.active:
        return "staff_inactive", "The staff member is inactive."
    head = _is_head(db, member.id, department)
    if action == HeadAction.ASSIGN.value:
        if not _has_dh(db, member.id):
            return "dh_role_required", "The person must hold the DH role before heading a department."
        if head:
            return "no_change", "The person already heads this department."
    elif not head:
        return "no_change", "The person does not head this department."
    return None


def propose(db: Session, *, actor: str, actor_roles: frozenset[str], staff_id: str, department: Department,
            action: HeadAction, reason_code: str, now: datetime) -> DepartmentHeadProposal:
    if staff_id == actor:
        raise _conflict("separation_of_duties", "Nobody proposes a change of their own privileges.")
    member = db.get(StaffMember, staff_id)
    if member is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such staff member.", details={"reason": "staff_unknown"})
    problem = _problem(db, member, department.value, action.value)
    if problem is not None:
        raise _conflict(*problem)
    if db.scalar(select(DepartmentHeadProposal.id).where(
            DepartmentHeadProposal.staff_id == staff_id, DepartmentHeadProposal.department == department.value,
            DepartmentHeadProposal.state == ProposalState.PENDING.value)) is not None:
        raise _conflict("proposal_pending", "An open proposal for this person and department exists.")
    proposal = DepartmentHeadProposal(staff_id=staff_id, department=department.value, action=action.value,
                                      state=ProposalState.PENDING.value, reason_code=reason_code,
                                      proposed_by=actor, proposed_at=now)
    db.add(proposal)
    db.flush()
    record(db, kind="department_head.proposed", actor=actor, roles=actor_roles, subject=item_id(proposal),
           department=department.value, reason_code=reason_code, now=now,
           after={"staff_id": staff_id, "department": department.value, "action": action.value})
    return proposal


def decide(db: Session, *, item: str, actor: str, actor_roles: frozenset[str], approve: bool,
           reason_code: str | None, now: datetime) -> DepartmentHeadProposal:
    proposal = db.get(DepartmentHeadProposal, parse_item_id(item), with_for_update=True)
    if proposal is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Approval item not found.", details={"reason": "approval_unknown"})
    if proposal.state != ProposalState.PENDING.value:
        raise _conflict("already_decided", "This item has already been decided.")
    if actor in (proposal.proposed_by, proposal.staff_id):
        raise _conflict("separation_of_duties", "The approver must be a different person from the proposer and "
                                                "from the person concerned.")
    if not approve and not reason_code:
        raise ApiError(ErrorCode.VALIDATION, "A reason_code is required to reject.",
                       details={"reason": "note_required"})
    before = {"is_head": _is_head(db, proposal.staff_id, proposal.department)}
    if approve:
        problem = _problem(db, db.get(StaffMember, proposal.staff_id), proposal.department, proposal.action)
        if problem is not None:
            raise _conflict("state_changed", f"The change no longer applies: {problem[1]}")
    proposal.state = (ProposalState.APPROVED if approve else ProposalState.REJECTED).value
    proposal.decided_by, proposal.decided_at, proposal.decision_note = actor, now, reason_code
    record(db, kind="approval.decided", actor=actor, roles=actor_roles, subject=item_id(proposal),
           department=proposal.department, reason_code=reason_code, now=now,
           before={"status": ProposalState.PENDING.value}, after={"status": proposal.state})
    if approve:
        member = db.get(StaffMember, proposal.staff_id)
        assert member is not None  # checked by `_problem`
        if proposal.action == HeadAction.ASSIGN.value:
            assign_department(db, member, Department(proposal.department), head=True,
                              granted_by=f"approval:{item_id(proposal)}")
        else:
            row = db.scalar(select(StaffDepartmentAssignment).where(
                StaffDepartmentAssignment.staff_id == member.id,
                StaffDepartmentAssignment.department == proposal.department))
            assert row is not None
            row.is_head, row.granted_by = False, f"approval:{item_id(proposal)}"
        record(db, kind=f"department_head.{'assigned' if proposal.action == 'assign' else 'removed'}",
               actor=actor, roles=actor_roles, subject=f"staff:{proposal.staff_id}", department=proposal.department,
               reason_code=proposal.reason_code, now=now, before=before,
               after={"is_head": proposal.action == HeadAction.ASSIGN.value, "approval": item_id(proposal),
                      "proposed_by": proposal.proposed_by})
    db.flush()
    return proposal


def list_proposals(db: Session, *, state: ProposalState | None, limit: int, offset: int) -> dict[str, Any]:
    query = select(DepartmentHeadProposal).order_by(DepartmentHeadProposal.id.desc())
    if state is not None:
        query = query.where(DepartmentHeadProposal.state == state.value)
    rows = list(db.scalars(query))
    page = rows[offset:offset + limit]
    return {"items": [approval_item(p) for p in page], "limit": limit, "offset": offset, "total": len(rows),
            "has_more": offset + limit < len(rows)}
