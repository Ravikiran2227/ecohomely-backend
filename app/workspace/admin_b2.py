"""C1 section 3 T item 3, parity batch B2 (OLD_ADMIN_PARITY PM-03 staff admin, PM-26 exports). Staff realm only.

PM-03 staff and roles admin (heads stay with T2's `/operations/staff/department-head-proposals`; unlock and MFA reset
live in the Firebase staff realm, not in 05):
    GET  /operations/staff-admin/members?q=&active=&role=&department=     SA, AU
    POST /operations/staff-admin/members {email, display_name, role, reason_code, note?}    SA: creates the sign-in
         account and the staff record with NO role, and proposes the role (a different SA approves it below)
    GET  /operations/staff-admin/members/{staff_id}                        SA, AU (grants, pending proposal, history)
    POST /operations/staff-admin/members/{staff_id}/disable {reason_code, note?}    SA, one person (safety); never
         yourself, never the last active SA
    POST /operations/staff-admin/members/{staff_id}/proposals {action, role?, department?, reason_code, note?}   SA
         action: grant_role | revoke_role | join_department | leave_department | enable
    GET  /operations/staff-admin/proposals?state=                          SA, AU
    POST /operations/staff-admin/proposals/{sp-id}/decision {decision, reason_code?, note?}
         SA; never the proposer, never the person concerned; re-checked before it applies (409 `state_changed`)
PM-26 exports (ADM-EXP-001): always masked, formula-safe, at most EXPORT_MAX_ROWS rows; over 100 rows a different
person (DH of the dataset's department, or SA) approves; the requester alone downloads, until `expires_at`:
    GET  /operations/exports/datasets                                      any staff: what you may request
    POST /operations/exports {dataset, filter?, purpose_code}              the dataset's roles (see DATASETS)
    GET  /operations/exports?state=                                        own requests; approvers also see theirs
    POST /operations/exports/{ex-id}/decision {decision, reason_code?, note?}   DH of the department or SA
    GET  /operations/exports/{ex-id}/download                              the requester; text/csv

Every write and every download is audited. Errors carry `details.reason`."""

import csv
import io
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.models import StaffAuditEvent
from app.audit.service import record as audit
from app.auth.firebase_staff import staff_tenant
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.service_area.router import _refusals_roll_back
from app.staff import service as staff_service
from app.staff.directory import DirectoryUnavailable, EmailInUse, FirebaseStaffDirectory
from app.staff.departments import FIREBASE_TENANT_PREFIX, LOCAL_TENANT, combination_problem
from app.staff.models import Department, StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.staff.models import StaffRole as R
from app.stafftools.models import StaffPresence
from app.stafftools.router import PRESENCE_TTL
from app.workers.dependencies import DbSession
from app.workspace.catalog import EXPORT_DEPARTMENT, aware
from app.workspace.parity_models import EXPORT_SECOND_APPROVER_OVER, ExportRequest, StaffAccessProposal
from app.workspace.people import name_masked
from app.workspace.router import _no_contact, heads

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
StaffId = Annotated[str, PathParam(min_length=1, max_length=64)]
LEGACY = {R.OPERATIONS, R.QUALITY_REVIEWER}
GRANTABLE = frozenset(r for r in R if r not in LEGACY)  # Release 1 role codes only; legacy Entra roles are not granted
EXPORT_TTL = timedelta(hours=2)  # T-161: same ceiling as a contact reveal; a setting later if the project head asks
EXPORT_MAX_ROWS = 5000  # T-161: one file; larger pulls are a report, not an export


def _iso(value: datetime | None) -> str | None:
    return None if value is None else aware(value).isoformat()


def _fail(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _fail(ErrorCode.FORBIDDEN, message, "department_scope")


def _id(raw: str, prefix: str, reason: str) -> int:
    body = raw[len(prefix):] if raw.startswith(prefix) else ""
    if not body.isdigit() or len(body) > 12:
        raise _fail(ErrorCode.NOT_FOUND, "Not found.", reason)
    return int(body)


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason_code: Code | None = None
    note: Note | None = None

    @model_validator(mode="after")
    def _reject_needs_reason(self) -> "DecisionBody":
        if self.decision == "reject" and not (self.reason_code or self.note):
            raise ValueError("a rejection needs reason_code or note")
        if self.reason_code == "other" and not self.note:
            raise ValueError("note is required when reason_code is other")
        return self


# --- PM-03 staff admin ---------------------------------------------------------------------------------------------------


def _admin_reader(actor: StaffActor) -> None:
    _need(bool(actor.roles & {R.SA, R.AU}), "Only SA (and AU, read) administer staff.")


def _realm(member: StaffMember) -> str:
    tenant = member.entra_tenant_id or ""
    return "firebase" if tenant.startswith(FIREBASE_TENANT_PREFIX) else "local" if tenant == LOCAL_TENANT else "entra"


def _grants(db: Session, ids: list[str]) -> tuple[dict[str, list[str]], dict[str, list[dict[str, Any]]]]:
    roles: dict[str, list[str]] = {}
    for sid, role in db.execute(select(StaffRoleGrant.staff_id, StaffRoleGrant.role).where(
            StaffRoleGrant.staff_id.in_(ids)).order_by(StaffRoleGrant.role)):
        roles.setdefault(sid, []).append(role)
    depts: dict[str, list[dict[str, Any]]] = {}
    for sid, dept, head in db.execute(select(StaffDepartmentAssignment.staff_id, StaffDepartmentAssignment.department,
                                             StaffDepartmentAssignment.is_head).where(
            StaffDepartmentAssignment.staff_id.in_(ids)).order_by(StaffDepartmentAssignment.department)):
        depts.setdefault(sid, []).append({"department": dept, "is_head": bool(head)})
    return roles, depts


def _seen(db: Session, ids: list[str]) -> dict[str, datetime]:
    return {sid: aware(seen) for sid, seen in db.execute(select(StaffPresence.staff_id, func.max(StaffPresence.seen_at))
                                                         .where(StaffPresence.staff_id.in_(ids))
                                                         .group_by(StaffPresence.staff_id))}


def _member_rows(db: Session, members: list[StaffMember], now: datetime) -> list[dict[str, Any]]:
    ids = [m.id for m in members]
    roles, depts = _grants(db, ids)
    seen = _seen(db, ids)
    return [{"staff_id": m.id, "display_name": m.display_name, "active": m.active, "realm": _realm(m),
             "roles": roles.get(m.id, []), "departments": depts.get(m.id, []),
             "last_seen_at": _iso(seen.get(m.id)), "online": m.id in seen and seen[m.id] >= now - PRESENCE_TTL}
            for m in members]


def _emails(request: Request, members: list[StaffMember]) -> dict[str, str]:
    """staff id -> sign-in e-mail, read from the staff sign-in project (never stored here). Empty when the server has no
    key or the read fails: the list itself must not depend on it."""
    uids = {m.entra_object_id: m.id for m in members if _realm(m) == "firebase"}
    if not uids:
        return {}
    try:
        found = _directory(request).emails(list(uids))
    except DirectoryUnavailable:
        return {}
    return {uids[uid]: email for uid, email in found.items() if uid in uids}


@router.get("/staff-admin/members")
def members(request: Request, actor: AnyStaff, db: DbSession, now: Now, q: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
            active: bool | None = None, role: R | None = None,
            department: Department | None = None, limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
    _admin_reader(actor)
    query = select(StaffMember)
    if q:
        query = query.where(or_(StaffMember.id == q, func.lower(StaffMember.display_name).startswith(
            q.lower(), autoescape=True)))
    if active is not None:
        query = query.where(StaffMember.active.is_(active))
    if role is not None:
        query = query.where(StaffMember.id.in_(select(StaffRoleGrant.staff_id).where(StaffRoleGrant.role == role.value)))
    if department is not None:
        query = query.where(StaffMember.id.in_(select(StaffDepartmentAssignment.staff_id).where(
            StaffDepartmentAssignment.department == department.value)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = list(db.scalars(query.order_by(StaffMember.display_name, StaffMember.id).limit(limit).offset(offset)))
    emails = _emails(request, page)
    items = [{**row, "email": emails.get(row["staff_id"])} for row in _member_rows(db, page, now)]
    return {"items": items, "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


def _proposal(p: StaffAccessProposal) -> dict[str, Any]:
    return {"id": f"sp-{p.id}", "kind": "staff_access", "staff_id": p.staff_id, "action": p.action, "role": p.role,
            "department": p.department, "reason_code": p.reason_code, "note": p.note, "state": p.state,
            "proposed_by": p.proposed_by, "proposed_at": _iso(p.proposed_at), "decided_by": p.decided_by,
            "decided_at": _iso(p.decided_at), "decision_note": p.decision_note}


# Recorded as the decider when STAFF_SINGLE_ADMIN_ENABLED applies a change without a second person (the table's
# two_different_people check stays as it is; the audit row still names the SA who acted).
SINGLE_ADMIN = "single-admin-mode"


def _single_admin(request: Request) -> bool:
    return bool(request.app.state.settings.staff_single_admin_enabled)


def _close_pending(db: Session, staff_id: str, now: datetime) -> None:
    """Single-admin mode: a request still waiting for a second person is closed, so it cannot block the new one."""
    db.execute(update(StaffAccessProposal).where(StaffAccessProposal.staff_id == staff_id,
                                                 StaffAccessProposal.state == "pending").values(
        state="rejected", decided_by=SINGLE_ADMIN, decided_at=now, decision_note="replaced")
        .execution_options(synchronize_session=False))


def _apply_at_once(db: Session, row: StaffAccessProposal, m: StaffMember, actor: StaffActor, now: datetime) -> None:
    before = {"active": m.active, "roles": sorted(r.value for r in _held(db, m.id))}
    try:
        _apply(db, row, m)
    except staff_service.RoleCombinationRefused as refused:
        raise _fail(ErrorCode.CONFLICT, str(refused), "role_combination") from None
    row.state, row.decided_by, row.decided_at, row.decision_note = "approved", SINGLE_ADMIN, now, row.reason_code
    db.flush()
    audit(db, kind="staff_access.approved", actor=actor.subject, subject=f"staff:{m.id}", now=now,
          roles=_roles(actor), department="D12", reason_code=row.reason_code, before=before,
          after={"proposal": f"sp-{row.id}", "single_admin": True, "action": row.action, "role": row.role,
                 "department": row.department, "active": m.active,
                 "roles": sorted(r.value for r in _held(db, m.id))})


def _member(db: Session, staff_id: str) -> StaffMember:
    member = db.get(StaffMember, staff_id)
    if member is None:
        raise _fail(ErrorCode.NOT_FOUND, "No such staff member.", "staff_unknown")
    return member


class AddStaffBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254,
                                            pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    role: R
    reason_code: Code
    note: Note | None = None


def _directory(request: Request) -> Any:
    state = request.app.state
    if getattr(state, "staff_directory", None) is None:
        key = state.settings.staff_admin_firebase_key
        project = (state.settings.staff_firebase_project_id or "").strip()
        if key is None or not project:
            raise DirectoryUnavailable
        state.staff_directory = FirebaseStaffDirectory(project, key.get_secret_value())
    return state.staff_directory


@router.post("/staff-admin/members", status_code=201)
def add_member(body: AddStaffBody, request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """A new person: no access until a second SA approves the proposed role. The e-mail is neither stored nor audited."""
    with _refusals_roll_back(db):
        _need(R.SA in actor.roles, "Only SA adds staff members.")
        _no_contact(body.display_name, "display_name")
        _no_contact(body.note, "note")
        if body.role not in GRANTABLE:
            raise _fail(ErrorCode.CONFLICT, "Legacy roles are not granted.", "role_not_grantable")
        project = (request.app.state.settings.staff_firebase_project_id or "").strip()
        try:
            uid, password_email = _directory(request).ensure_staff_account(body.email, body.display_name)
        except EmailInUse:
            raise _fail(ErrorCode.CONFLICT, "This e-mail belongs to a customer or partner account; use another.",
                        "email_in_use") from None
        except DirectoryUnavailable:
            raise _fail(ErrorCode.UNAVAILABLE, "Adding staff is not set up or Firebase is unavailable.",
                        "staff_invite_unavailable") from None
        tenant = staff_tenant(project)
        existing = db.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == tenant,
                                                       StaffMember.entra_object_id == uid))
        if existing is not None and (not existing.active or _held(db, existing.id)):
            raise _fail(ErrorCode.CONFLICT, "This person is already a staff member; change their roles instead.",
                        "already_staff")
        m = staff_service.upsert_staff_member(db, tenant, uid, body.display_name)
        if _single_admin(request):
            _close_pending(db, m.id, now)
        row = StaffAccessProposal(staff_id=m.id, action="grant_role", role=body.role.value, department=None,
                                  reason_code=body.reason_code, note=body.note, state="pending",
                                  proposed_by=actor.subject, proposed_at=now)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            raise _fail(ErrorCode.CONFLICT, "This person already has an open access proposal.",
                        "proposal_pending") from None
        audit(db, kind="staff.added", actor=actor.subject, subject=f"staff:{m.id}", now=now, roles=_roles(actor),
              department="D12", reason_code=body.reason_code, after={"proposal": f"sp-{row.id}", "role": body.role.value})
        if _single_admin(request):
            _apply_at_once(db, row, m, actor, now)
        return {"staff_id": m.id, "proposal": _proposal(row), "password_email": password_email}


@router.get("/staff-admin/members/{staff_id}")
def member(staff_id: StaffId, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _admin_reader(actor)
    m = _member(db, staff_id)
    pending = db.scalar(select(StaffAccessProposal).where(StaffAccessProposal.staff_id == staff_id,
                                                          StaffAccessProposal.state == "pending"))
    history = db.scalars(select(StaffAuditEvent).where(StaffAuditEvent.subject == f"staff:{staff_id}").order_by(
        StaffAuditEvent.id.desc()).limit(20))
    return {**_member_rows(db, [m], now)[0], "pending_proposal": None if pending is None else _proposal(pending),
            "history": [{"kind": e.kind, "actor": e.actor, "at": _iso(e.created_at), "reason_code": e.reason_code}
                        for e in history],
            "managed_elsewhere": {"invite": "firebase_staff_realm", "mfa_reset": "firebase_staff_realm",
                                  "unlock": "firebase_staff_realm",
                                  "department_head": "/operations/staff/department-head-proposals"}}


def _active_super_admins(db: Session) -> set[str]:
    return set(db.scalars(select(StaffRoleGrant.staff_id).join(StaffMember, StaffMember.id == StaffRoleGrant.staff_id)
                          .where(StaffRoleGrant.role == R.SA.value, StaffMember.active.is_(True))))


class DisableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None


@router.post("/staff-admin/members/{staff_id}/disable")
def disable(staff_id: StaffId, body: DisableBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(R.SA in actor.roles, "Only SA disables staff accounts.")
        _no_contact(body.note, "note")
        if staff_id == actor.subject:
            raise _fail(ErrorCode.CONFLICT, "Nobody disables their own account.", "separation_of_duties")
        m = db.get(StaffMember, staff_id, with_for_update=True)
        if m is None:
            raise _fail(ErrorCode.NOT_FOUND, "No such staff member.", "staff_unknown")
        if not m.active:
            raise _fail(ErrorCode.CONFLICT, "This account is already disabled.", "already_inactive")
        if _active_super_admins(db) == {staff_id}:
            raise _fail(ErrorCode.CONFLICT, "The last active SA is never disabled.", "last_super_admin")
        m.active = False
        db.flush()
        audit(db, kind="staff.disabled", actor=actor.subject, subject=f"staff:{staff_id}", now=now,
              roles=_roles(actor), department="D12", reason_code=body.reason_code, before={"active": True},
              after={"active": False, "note": body.note})
        return {"staff_id": staff_id, "active": False, "changed": True}


class AccessBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["grant_role", "revoke_role", "join_department", "leave_department", "enable"]
    role: R | None = None
    department: Department | None = None
    reason_code: Code
    note: Note | None = None

    @model_validator(mode="after")
    def _pairs(self) -> "AccessBody":
        if (self.action in ("grant_role", "revoke_role")) != (self.role is not None):
            raise ValueError("role goes with grant_role / revoke_role only")
        if (self.action in ("join_department", "leave_department")) != (self.department is not None):
            raise ValueError("department goes with join_department / leave_department only")
        return self


def _held(db: Session, staff_id: str) -> frozenset[R]:
    return frozenset(R(r) for r in db.scalars(select(StaffRoleGrant.role).where(StaffRoleGrant.staff_id == staff_id)))


def _assignment(db: Session, staff_id: str, department: str) -> StaffDepartmentAssignment | None:
    return db.scalar(select(StaffDepartmentAssignment).where(StaffDepartmentAssignment.staff_id == staff_id,
                                                             StaffDepartmentAssignment.department == department))


def _problem(db: Session, m: StaffMember, action: str, role: str | None, department: str | None) -> tuple[str, str] | None:
    """Why the change would not make sense now, or None."""
    held = _held(db, m.id)
    if action == "enable":
        return ("no_change", "The account is active.") if m.active else None
    if not m.active:
        return "staff_inactive", "Re-enable the account first."
    if action == "grant_role":
        r = R(role or "")
        if r not in GRANTABLE:
            return "role_not_grantable", "Legacy roles are not granted."
        if r in held:
            return "no_change", "The person already holds this role."
        problem = combination_problem(held | {r})
        return ("role_combination", problem) if problem else None
    if action == "revoke_role":
        r = R(role or "")
        if r not in held:
            return "no_change", "The person does not hold this role."
        if r == R.SA and _active_super_admins(db) == {m.id}:
            return "last_super_admin", "The last active SA keeps the role."
        return None
    row = _assignment(db, m.id, department or "")
    if action == "join_department":
        return ("no_change", "The person is already in this department.") if row is not None else None
    if row is None:
        return "no_change", "The person is not in this department."
    if row.is_head:
        return "head_assignment", "Remove the head assignment first (department-head proposals)."
    return None


@router.post("/staff-admin/members/{staff_id}/proposals", status_code=201)
def propose_access(staff_id: StaffId, body: AccessBody, request: Request, actor: AnyStaff, db: DbSession,
                   now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(R.SA in actor.roles, "Only SA proposes staff access changes.")
        _no_contact(body.note, "note")
        if staff_id == actor.subject:
            raise _fail(ErrorCode.CONFLICT, "Nobody proposes a change of their own access.", "separation_of_duties")
        m = _member(db, staff_id)
        role = body.role.value if body.role else None
        dept = body.department.value if body.department else None
        problem = _problem(db, m, body.action, role, dept)
        if problem is not None:
            raise _fail(ErrorCode.CONFLICT, problem[1], problem[0])
        if _single_admin(request):
            _close_pending(db, staff_id, now)
        row = StaffAccessProposal(staff_id=staff_id, action=body.action, role=role, department=dept,
                                  reason_code=body.reason_code, note=body.note, state="pending",
                                  proposed_by=actor.subject, proposed_at=now)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            raise _fail(ErrorCode.CONFLICT, "This person already has an open access proposal.",
                        "proposal_pending") from None
        audit(db, kind="staff_access.proposed", actor=actor.subject, subject=f"staff:{staff_id}", now=now,
              roles=_roles(actor), department="D12", reason_code=body.reason_code,
              after={"proposal": f"sp-{row.id}", "action": body.action, "role": role, "department": dept})
        if _single_admin(request):
            _apply_at_once(db, row, m, actor, now)
        return _proposal(row)


@router.get("/staff-admin/proposals")
def access_proposals(actor: AnyStaff, db: DbSession, state: Literal["pending", "approved", "rejected"] | None = None,
                     limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
    _admin_reader(actor)
    query = select(StaffAccessProposal)
    if state is not None:
        query = query.where(StaffAccessProposal.state == state)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(StaffAccessProposal.id.desc()).limit(limit).offset(offset))
    return {"items": [_proposal(p) for p in rows], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


def _apply(db: Session, p: StaffAccessProposal, m: StaffMember) -> None:
    granted_by = f"approval:sp-{p.id}"
    if p.action == "enable":
        m.active = True
    elif p.action == "grant_role":
        staff_service.grant_role(db, m, R(p.role or ""), granted_by)
    elif p.action == "revoke_role":
        staff_service.revoke_role(db, m, R(p.role or ""))
    elif p.action == "join_department":
        staff_service.assign_department(db, m, Department(p.department or ""), head=False, granted_by=granted_by)
    else:
        staff_service.unassign_department(db, m, Department(p.department or ""))
    db.flush()


@router.post("/staff-admin/proposals/{proposal_id}/decision")
def decide_access(proposal_id: Annotated[str, PathParam(pattern=r"^sp-\d{1,12}$")], body: DecisionBody,
                  actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _need(R.SA in actor.roles, "Only SA decides staff access changes.")
        _no_contact(body.note, "note")
        p = db.get(StaffAccessProposal, _id(proposal_id, "sp-", "approval_unknown"), with_for_update=True)
        if p is None:
            raise _fail(ErrorCode.NOT_FOUND, "No such proposal.", "approval_unknown")
        if actor.subject in (p.proposed_by, p.staff_id):
            raise _fail(ErrorCode.FORBIDDEN, "The approver is neither the proposer nor the person concerned.",
                        "two_person_rule")
        if p.state != "pending":
            raise _fail(ErrorCode.CONFLICT, "This proposal is already decided.", "already_decided")
        m = db.get(StaffMember, p.staff_id, with_for_update=True)
        assert m is not None  # foreign key, RESTRICT
        approve = body.decision == "approve"
        if approve:
            problem = _problem(db, m, p.action, p.role, p.department)
            if problem is not None:
                raise _fail(ErrorCode.CONFLICT, f"The change no longer applies: {problem[1]}", "state_changed",
                            cause=problem[0])
        to = "approved" if approve else "rejected"
        done = db.execute(update(StaffAccessProposal).where(StaffAccessProposal.id == p.id,
                                                            StaffAccessProposal.state == "pending").values(
            state=to, decided_by=actor.subject, decided_at=now,
            decision_note=body.note or body.reason_code).execution_options(synchronize_session=False)).rowcount
        if not done:
            raise _fail(ErrorCode.CONFLICT, "This proposal is already decided.", "already_decided")
        before = {"active": m.active, "roles": sorted(r.value for r in _held(db, m.id))}
        if approve:
            try:
                _apply(db, p, m)
            except staff_service.RoleCombinationRefused as refused:
                raise _fail(ErrorCode.CONFLICT, str(refused), "state_changed", cause="role_combination") from None
        db.refresh(p)
        audit(db, kind=f"staff_access.{to}", actor=actor.subject, subject=f"staff:{p.staff_id}", now=now,
              roles=_roles(actor), department="D12", reason_code=body.reason_code or p.reason_code, before=before,
              after={"proposal": proposal_id, "state": to, "action": p.action, "role": p.role,
                     "department": p.department, "proposed_by": p.proposed_by,
                     "active": m.active, "roles": sorted(r.value for r in _held(db, m.id))})
        db.flush()
        return _proposal(p)


# --- PM-26 exports --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Dataset:
    code: str
    department: str
    roles: frozenset[R]  # who may request (plus the DH heading `department`, SA, AU)
    filters: tuple[str, ...]
    columns: tuple[str, ...]


DATASETS: dict[str, Dataset] = {d.code: d for d in (
    Dataset("customers", "D1", frozenset({R.CM}), ("active", "blocked"),
            ("customer_id", "name_masked", "phone_masked", "state")),
    Dataset("partners", "D2", frozenset({R.PM}), ("active", "inactive"),
            ("worker_id", "name_masked", "phone_masked", "service_category", "workforce_type", "active")),
    Dataset("jobs", "D4", frozenset({R.IO, R.FO}), ("open", "completed"),
            ("job_id", "status", "service_category", "area", "service_pincode", "scheduled_at", "partner_assigned",
             "customer_id")),
    Dataset("regular_bookings", "D3", frozenset({R.BO}), ("exceptions",),
            ("booking_id", "status", "profession", "city", "scheduled_at", "payment_status", "total_minor")),
)}
assert {d.code: d.department for d in DATASETS.values()} == EXPORT_DEPARTMENT
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def may_request(actor: StaffActor, ds: Dataset) -> bool:
    return bool(actor.roles & (ds.roles | {R.SA, R.AU})) or heads(actor, ds.department)


def may_approve(actor: StaffActor, ds: Dataset) -> bool:
    return R.SA in actor.roles or heads(actor, ds.department)


def _query(ds: Dataset, filter_code: str | None, now: datetime) -> Any:
    from app.customers.models import Customer
    from app.jobs.enums import TERMINAL_STATUSES
    from app.jobs.models import Job
    from app.regular_rm.models import RegularRmBooking as B
    from app.workers.models import Worker

    if ds.code == "customers":
        q = select(Customer).order_by(Customer.id)
        return q if filter_code is None else q.where(Customer.active.is_(filter_code == "active"))
    if ds.code == "partners":
        q = select(Worker).order_by(Worker.id)
        return q if filter_code is None else q.where(Worker.active.is_(filter_code == "active"))
    if ds.code == "jobs":
        q = select(Job).order_by(Job.id)
        if filter_code == "open":
            return q.where(Job.status.not_in(sorted(s.value for s in TERMINAL_STATUSES)))
        return q if filter_code is None else q.where(Job.status == "completed")
    q = select(B).order_by(B.booking_id)
    if filter_code == "exceptions":
        q = q.where(or_(B.status.in_(("pending",)) & (B.scheduled_at < now),
                        B.additional_work_status.in_(("requested", "pending")),
                        (B.status == "completed") & (B.payment_status != "paid")))
    return q


def _row(ds: Dataset, obj: Any) -> list[Any]:
    from app.teams.service import phone_masked

    if ds.code == "customers":
        return [obj.id, name_masked(obj.name), phone_masked(obj.phone_e164) if obj.phone_e164 else None,
                "active" if obj.active else "blocked"]
    if ds.code == "partners":
        return [obj.id, name_masked(obj.name), phone_masked(obj.phone) if obj.phone else None, obj.service_category,
                obj.workforce_type, obj.active]
    if ds.code == "jobs":
        return [obj.id, obj.status, obj.service_category, obj.area, obj.service_pincode, _iso(obj.scheduled_at),
                obj.assigned_worker_id is not None, obj.customer_id]
    return [obj.booking_id, obj.status, obj.profession, obj.city, _iso(obj.scheduled_at), obj.payment_status,
            obj.total_minor]


def safe_cell(value: Any) -> str:
    """ADM-EXP-001: a cell that a spreadsheet would read as a formula is neutralised with a leading quote."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(FORMULA_START) else text


def _export(e: ExportRequest, now: datetime) -> dict[str, Any]:
    expired = e.state == "ready" and e.expires_at is not None and aware(e.expires_at) <= now
    return {"id": f"ex-{e.id}", "dataset": e.dataset, "filter": e.filter_code, "row_count": e.row_count,
            "purpose_code": e.purpose_code, "state": "expired" if expired else e.state,
            "needs_second_approver": e.row_count > EXPORT_SECOND_APPROVER_OVER, "masked": True,
            "requested_by": e.requested_by, "requested_at": _iso(e.requested_at), "decided_by": e.decided_by,
            "decided_at": _iso(e.decided_at), "decision_note": e.decision_note, "expires_at": _iso(e.expires_at),
            "downloads": e.downloads}


def _regular_on(request: Request, ds: Dataset) -> None:
    if ds.code == "regular_bookings" and not request.app.state.settings.regular_read_model_enabled:
        raise _fail(ErrorCode.NOT_FOUND, "The Regular read model is off.", "read_model_off")


@router.get("/exports/datasets")
def datasets(actor: AnyStaff) -> dict[str, Any]:
    return {"masked": True, "second_approver_over": EXPORT_SECOND_APPROVER_OVER, "max_rows": EXPORT_MAX_ROWS,
            "download_minutes": int(EXPORT_TTL.total_seconds() // 60),
            "items": [{"dataset": d.code, "department": d.department, "filters": list(d.filters),
                       "columns": list(d.columns), "may_approve": may_approve(actor, d)}
                      for d in DATASETS.values() if may_request(actor, d)]}


class ExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: Literal["customers", "partners", "jobs", "regular_bookings"]
    filter: Annotated[str, StringConstraints(max_length=32)] | None = None
    purpose_code: Code
    masked: Literal[True] = True  # Release 1: an unmasked export is refused (no reason code unlocks it)


@router.post("/exports", status_code=201)
def request_export(body: ExportBody, request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        ds = DATASETS[body.dataset]
        _need(may_request(actor, ds), "You may export only your own department's data.")
        if body.filter is not None and body.filter not in ds.filters:
            raise _fail(ErrorCode.VALIDATION, "Unknown filter for this dataset.", "filter_invalid",
                        allowed=list(ds.filters))
        _regular_on(request, ds)
        count = db.scalar(select(func.count()).select_from(_query(ds, body.filter, now).subquery())) or 0
        if count > EXPORT_MAX_ROWS:
            raise _fail(ErrorCode.VALIDATION, "Too many rows for one export; narrow the filter.", "too_many_rows",
                        row_count=count, max_rows=EXPORT_MAX_ROWS)
        ready = count <= EXPORT_SECOND_APPROVER_OVER
        row = ExportRequest(dataset=ds.code, filter_code=body.filter, row_count=count, purpose_code=body.purpose_code,
                            state="ready" if ready else "pending", requested_by=actor.subject, requested_at=now,
                            expires_at=now + EXPORT_TTL if ready else None, downloads=0)
        db.add(row)
        db.flush()
        audit(db, kind="export.requested", actor=actor.subject, subject=f"export:ex-{row.id}", now=now,
              roles=_roles(actor), department=ds.department, reason_code=body.purpose_code,
              after={"dataset": ds.code, "filter": body.filter, "row_count": count, "state": row.state})
        return _export(row, now)


@router.get("/exports")
def exports(actor: AnyStaff, db: DbSession, now: Now,
            state: Literal["pending", "ready", "rejected"] | None = None, limit: Limit = 50,
            offset: Offset = 0) -> dict[str, Any]:
    approvable = [d.code for d in DATASETS.values() if may_approve(actor, d)]
    query = select(ExportRequest)
    if not actor.roles & {R.SA, R.AU}:
        query = query.where(or_(ExportRequest.requested_by == actor.subject, ExportRequest.dataset.in_(approvable)))
    if state is not None:
        query = query.where(ExportRequest.state == state)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(ExportRequest.id.desc()).limit(limit).offset(offset))
    return {"items": [_export(e, now) for e in rows], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


ExportId = Annotated[str, PathParam(pattern=r"^ex-\d{1,12}$")]


def _load_export(db: Session, raw: str) -> ExportRequest:
    e = db.get(ExportRequest, _id(raw, "ex-", "export_unknown"))
    if e is None:
        raise _fail(ErrorCode.NOT_FOUND, "No such export.", "export_unknown")
    return e


@router.post("/exports/{export_id}/decision")
def decide_export(export_id: ExportId, body: DecisionBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        _no_contact(body.note, "note")
        e = _load_export(db, export_id)
        ds = DATASETS[e.dataset]
        _need(may_approve(actor, ds), "The head of the department or SA approves large exports.")
        if e.requested_by == actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "The requester does not approve their own export.", "two_person_rule")
        approve = body.decision == "approve"
        values: dict[str, Any] = {"state": "ready" if approve else "rejected", "decided_by": actor.subject,
                                  "decided_at": now, "decision_note": body.note or body.reason_code}
        if approve:
            values["expires_at"] = now + EXPORT_TTL
        done = db.execute(update(ExportRequest).where(ExportRequest.id == e.id, ExportRequest.state == "pending")
                          .values(**values).execution_options(synchronize_session=False)).rowcount
        if not done:
            raise _fail(ErrorCode.CONFLICT, "This export is already decided.", "already_decided")
        db.refresh(e)
        audit(db, kind=f"export.{'approved' if approve else 'rejected'}", actor=actor.subject,
              subject=f"export:{export_id}", now=now, roles=_roles(actor), department=ds.department,
              reason_code=body.reason_code, before={"state": "pending"}, after={"state": e.state})
        db.flush()
        return _export(e, now)


@router.get("/exports/{export_id}/download")
def download(export_id: ExportId, request: Request, actor: AnyStaff, db: DbSession, now: Now) -> Response:
    with _refusals_roll_back(db):
        e = _load_export(db, export_id)
        if e.requested_by != actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "Only the requester downloads an export.", "not_requester")
        if e.state != "ready":
            raise _fail(ErrorCode.CONFLICT, f"This export is {e.state}.", "export_not_ready", state=e.state)
        if e.expires_at is None or aware(e.expires_at) <= now:
            raise _fail(ErrorCode.CONFLICT, "This export has expired; request it again.", "export_expired")
        ds = DATASETS[e.dataset]
        if not may_request(actor, ds):  # roles may have changed since the request
            raise _fail(ErrorCode.FORBIDDEN, "You may export only your own department's data.", "department_scope")
        _regular_on(request, ds)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(ds.columns)
        rows = 0
        for obj in db.scalars(_query(ds, e.filter_code, now).limit(e.row_count)):
            writer.writerow([safe_cell(v) for v in _row(ds, obj)])
            rows += 1
        db.execute(update(ExportRequest).where(ExportRequest.id == e.id).values(downloads=ExportRequest.downloads + 1)
                   .execution_options(synchronize_session=False))
        audit(db, kind="export.downloaded", actor=actor.subject, subject=f"export:{export_id}", now=now,
              roles=_roles(actor), department=ds.department, after={"rows": rows, "masked": True})
        db.flush()
        name = f"ecohomely-{e.dataset}-{export_id}.csv"
        return Response(content=buffer.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
