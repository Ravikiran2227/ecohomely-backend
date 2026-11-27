"""C1 section 3 T item 1 (handover 10O): department workspace backend. Staff realm only.

    GET  /operations/departments                                   any staff: the 12 departments (header data)
    GET  /operations/departments/{d}/queue?filter=all|unassigned|mine&kind=&limit=&offset=     viewers of d
    GET  /operations/departments/{d}/team                          viewers of d: roster, roles, presence, open counts
    GET  /operations/departments/{d}/settings                      viewers of d: SLA targets, queue kinds (read only)
    GET  /operations/departments/{d}/handoffs?direction=in|out|all&state=&limit=&offset=      viewers of d
    POST /operations/work-items/{kind}/{ref}/claim                 a claim role of the kind, or the DH heading it
    POST /operations/work-items/{kind}/{ref}/release               the assignee
    POST /operations/work-items/{kind}/{ref}/reassign {assignee_id|null, reason_code, note?, expected_assignee_id?}
                                                                   the DH heading the item's department, or SA
    POST /operations/handoffs {from_department, to_department, item_type?, item_ref?, note}
    POST /operations/handoffs/{id}/accept | /done {note?} | /return {reason_code, note?}

Viewers of a department: its members (a role whose home is the department), the DH heading it, SA and AU (read),
OC for D4. A claim is a compare-and-set: 409 `already_claimed` when someone else holds the item. A proposer never
claims or is given a two-person item (403 `two_person_rule`); the approval routes keep their own checks. Every
claim, release, reassignment and handoff change is audited. Notes refuse a phone number or e-mail
(422 `contact_in_text`)."""

from collections import Counter
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import LEGACY_ALIAS, StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.service_area.router import _refusals_roll_back
from app.staff.departments import ROLE_HOME_DEPARTMENT, scope
from app.staff.models import Department, StaffDepartmentAssignment, StaffMember, StaffRoleGrant
from app.staff.models import StaffRole as R
from app.stafftools.models import StaffPresence
from app.stafftools.router import PRESENCE_TTL
from app.support.models import SupportTicket
from app.tolet.service import CONTACT_LIKE
from app.workers.dependencies import DbSession
from app.workspace import catalog
from app.workspace.catalog import DEPARTMENTS, KINDS, Item, aware, sla_state
from app.workspace.models import DepartmentHandoff, WorkItemAssignment

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Dept = Annotated[str, PathParam(pattern=r"^D([1-9]|1[0-4])$")]
Ref = Annotated[str, PathParam(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
DeptBody = Annotated[str, StringConstraints(pattern=r"^D([1-9]|1[0-4])$")]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
RANK = {"breached": 0, "warning": 1, "ok": 2, "none": 3}


def _iso(value: datetime | None) -> str | None:
    return None if value is None else aware(value).isoformat()


def _fail(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def _no_contact(text: str | None, field: str) -> None:
    if text and CONTACT_LIKE.search(text):
        raise _fail(ErrorCode.VALIDATION, "Notes may not hold a phone number or e-mail address.", "contact_in_text",
                    field=field)


# --- department scope ------------------------------------------------------------------------------------------------


def member_departments(actor: StaffActor) -> set[str]:
    return ({ROLE_HOME_DEPARTMENT[r].value for r in actor.roles if r in ROLE_HOME_DEPARTMENT}
            | {d.value for d in actor.head_of})


def heads(actor: StaffActor, department: str) -> bool:
    return R.DH in actor.roles and department in {d.value for d in actor.head_of}


def may_view(actor: StaffActor, department: str) -> bool:
    return bool(actor.roles & {R.SA, R.AU}) or department in member_departments(actor) or (
        department == "D4" and R.OC in actor.roles)


def may_act_for(actor: StaffActor, department: str) -> bool:
    """Send from / accept into a department: its members, its head, or SA (SA also acts for the shells D5, D6, D8,
    which have no staff roles yet). AU never acts."""
    if R.AU in actor.roles and len(actor.roles) == 1:
        return False
    return R.SA in actor.roles or department in member_departments(actor)


def _department(code: str) -> str:
    if code not in DEPARTMENTS:
        raise _fail(ErrorCode.NOT_FOUND, "No such department.", "department_unknown")
    return code


def _viewer(actor: StaffActor, department: str) -> str:
    _department(department)
    if not may_view(actor, department):
        raise _fail(ErrorCode.FORBIDDEN, "You may see only your own department.", "department_scope",
                    department=department)
    return department


# --- assignments -------------------------------------------------------------------------------------------------------


def _assignments(db: Session, items: list[Item]) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    tickets = [i.ref for i in items if i.kind == "ticket"]
    if tickets:
        for tid, assignee in db.execute(select(SupportTicket.id, SupportTicket.assignee_id).where(
                SupportTicket.id.in_(tickets))):
            out[("ticket", tid)] = {"assignee_id": assignee, "version": None, "claimed_at": None}
    others = {(i.kind, i.ref) for i in items if i.kind != "ticket"}
    if others:
        kinds = {k for k, _ in others}
        refs = {r for _, r in others}
        for row in db.scalars(select(WorkItemAssignment).where(WorkItemAssignment.item_kind.in_(kinds),
                                                               WorkItemAssignment.item_ref.in_(refs))):
            if (row.item_kind, row.item_ref) in others:
                out[(row.item_kind, row.item_ref)] = {"assignee_id": row.assignee_id, "version": row.version,
                                                      "claimed_at": _iso(row.claimed_at)}
    return out


def _names(db: Session, ids: set[str]) -> dict[str, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict(db.execute(select(StaffMember.id, StaffMember.display_name).where(StaffMember.id.in_(ids))).all())


def may_claim(actor: StaffActor, item: Item) -> bool:
    spec = KINDS[item.kind]
    return bool(actor.roles & spec.claim_roles) or heads(actor, item.department)


def _view_item(item: Item, assignment: dict[str, Any] | None, names: dict[str, str], actor: StaffActor,
               now: datetime) -> dict[str, Any]:
    a = assignment or {"assignee_id": None, "version": None, "claimed_at": None}
    spec = KINDS[item.kind]
    proposed_by_me = item.proposer is not None and item.proposer == actor.subject
    return {"kind": item.kind, "ref": item.ref, "department": item.department, "title": item.title,
            "since": _iso(item.since), "sla_due_at": _iso(item.due), "sla_state": sla_state(item.since, item.due, now),
            "assignee_id": a["assignee_id"], "assignee_name": names.get(a["assignee_id"] or ""),
            "claimed_at": a["claimed_at"], "version": a["version"], "two_person": spec.two_person,
            "proposed_by_me": proposed_by_me,
            "can_claim": a["assignee_id"] is None and may_claim(actor, item) and not proposed_by_me}


def _sorted(views: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(views, key=lambda i: (RANK[i["sla_state"]], i["sla_due_at"] or "9999", i["since"] or "", i["ref"]))


# --- departments, queue, team, settings -------------------------------------------------------------------------------


def _all_items(db: Session, now: datetime, settings: Any) -> list[Item]:
    items: list[Item] = []
    for spec in KINDS.values():
        items.extend(spec.collect(db, now, settings))
    return items


def _roster(db: Session, scoping: str) -> list[dict[str, Any]]:
    """Every active staff member with their effective roles, departments and headed departments."""
    grants: dict[str, set[R]] = {}
    for staff_id, role in db.execute(select(StaffRoleGrant.staff_id, StaffRoleGrant.role)):
        grants.setdefault(staff_id, set()).add(R(role))
    assigned: dict[str, dict[Department, bool]] = {}
    for staff_id, dept, is_head in db.execute(select(StaffDepartmentAssignment.staff_id,
                                                     StaffDepartmentAssignment.department,
                                                     StaffDepartmentAssignment.is_head)):
        assigned.setdefault(staff_id, {})[Department(dept)] = bool(is_head)
    out = []
    for member in db.scalars(select(StaffMember).where(StaffMember.active.is_(True)).order_by(StaffMember.id)):
        granted = frozenset(grants.get(member.id, set()))
        assigns = assigned.get(member.id, {})
        scoped = scope(granted, assigns, scoping)
        roles = frozenset(LEGACY_ALIAS.get(r, r) for r in scoped.roles)
        headed = {d.value for d, h in assigns.items() if h} if R.DH in roles else set()
        out.append({"staff_id": member.id, "display_name": member.display_name, "roles": roles,
                    "departments": {d.value for d in scoped.departments} | headed, "head_of": headed})
    return out


def _presence(db: Session, now: datetime) -> dict[str, datetime]:
    return {sid: aware(seen) for sid, seen in db.execute(
        select(StaffPresence.staff_id, func.max(StaffPresence.seen_at)).where(
            StaffPresence.seen_at >= now - PRESENCE_TTL).group_by(StaffPresence.staff_id))}


def _health(states: list[str]) -> str:
    return "breach" if "breached" in states else "warn" if "warning" in states else "ok"


@router.get("/departments")
def departments(request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    settings = request.app.state.settings
    roster = _roster(db, str(settings.staff_department_scoping))
    online = _presence(db, now)
    items = _all_items(db, now, settings)
    assigned = _assignments(db, items)
    waiting = dict(db.execute(select(DepartmentHandoff.to_department, func.count()).where(
        DepartmentHandoff.state == "sent").group_by(DepartmentHandoff.to_department)).all())
    out = []
    for code, (name, status) in DEPARTMENTS.items():
        team = [m for m in roster if code in m["departments"]]
        row: dict[str, Any] = {
            "code": code, "number": int(code[1:]), "name": name, "status": status,
            "heads": [{"staff_id": m["staff_id"], "display_name": m["display_name"]} for m in team
                      if code in m["head_of"]],
            "team_size": len(team), "online": sum(1 for m in team if m["staff_id"] in online),
            "viewable": may_view(actor, code)}
        if row["viewable"]:  # counts and health only for a department you may see (D7 figures: P4 row 36)
            mine = [i for i in items if i.department == code]
            row.update({"open_items": len(mine),
                        "unassigned": sum(1 for i in mine if not (assigned.get((i.kind, i.ref)) or {}).get("assignee_id")),
                        "sla_health": _health([sla_state(i.since, i.due, now) for i in mine]),
                        "handoffs_waiting": int(waiting.get(code, 0))})
        out.append(row)
    return {"generated_at": _iso(now), "departments": out}


@router.get("/departments/{department}/queue")
def queue(department: Dept, request: Request, actor: AnyStaff, db: DbSession, now: Now,
          view: Annotated[Literal["all", "unassigned", "mine"], Query(alias="filter")] = "all",
          kind: Annotated[str | None, Query(max_length=32)] = None,
          limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _viewer(actor, department)
    if kind is not None and (kind not in KINDS or department not in KINDS[kind].departments):
        raise _fail(ErrorCode.VALIDATION, "This department has no such queue.", "kind_invalid")
    items = catalog.open_items(db, now, request.app.state.settings, department, kind)
    assigned = _assignments(db, items)
    names = _names(db, {a["assignee_id"] for a in assigned.values() if a["assignee_id"]})
    views = _sorted([_view_item(i, assigned.get((i.kind, i.ref)), names, actor, now) for i in items])
    counts = {"all": len(views), "unassigned": sum(1 for v in views if v["assignee_id"] is None),
              "mine": sum(1 for v in views if v["assignee_id"] == actor.subject)}
    if view == "unassigned":
        views = [v for v in views if v["assignee_id"] is None]
    elif view == "mine":
        views = [v for v in views if v["assignee_id"] == actor.subject]
    return {"department": department, "filter": view, "counts": counts, "items": views[offset:offset + limit],
            "limit": limit, "offset": offset, "total": len(views), "has_more": offset + limit < len(views)}


@router.get("/departments/{department}/team")
def team(department: Dept, request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _viewer(actor, department)
    settings = request.app.state.settings
    members = [m for m in _roster(db, str(settings.staff_department_scoping)) if department in m["departments"]]
    online = _presence(db, now)
    items = catalog.open_items(db, now, settings, department)
    assigned = _assignments(db, items)
    load = Counter(a["assignee_id"] for a in assigned.values() if a["assignee_id"])
    rows = [{"staff_id": m["staff_id"], "display_name": m["display_name"],
             "roles": sorted(r.value for r in m["roles"] if ROLE_HOME_DEPARTMENT.get(r, None) is not None
                             and ROLE_HOME_DEPARTMENT[r].value == department)
             + (["dh"] if department in m["head_of"] else []),
             "is_head": department in m["head_of"], "online": m["staff_id"] in online,
             "last_seen_at": _iso(online.get(m["staff_id"])), "open_items": load.get(m["staff_id"], 0)}
            for m in members]
    rows.sort(key=lambda r: (not r["is_head"], not r["online"], r["display_name"]))
    return {"department": department, "name": DEPARTMENTS[department][0], "status": DEPARTMENTS[department][1],
            "members": rows, "team_size": len(rows), "online": sum(1 for r in rows if r["online"]),
            "open_items": len(items), "unassigned": len(items) - sum(1 for i in items if (assigned.get(
                (i.kind, i.ref)) or {}).get("assignee_id")), "presence_ttl_seconds": int(PRESENCE_TTL.total_seconds())}


@router.get("/departments/{department}/settings")
def department_settings(department: Dept, request: Request, actor: AnyStaff) -> dict[str, Any]:
    _viewer(actor, department)
    s = request.app.state.settings
    sla: dict[str, Any] = {"warning_fraction": catalog.WARNING,
                           "command_center_warn_minutes": getattr(s, "command_center_warn_minutes", None)}
    if department == "D9":
        sla.update({"ticket_first_response_business_hours": s.support_first_response_business_hours,
                    "ticket_resolution_hours": s.support_resolution_hours,
                    "ticket_safety_minutes": s.support_safety_minutes,
                    "business_hours_ist": {"start": s.support_business_start_hour, "end": s.support_business_end_hour,
                                           "days_per_week": s.support_business_days}})
    if department == "D4":
        sla.update({"sos_ack_minutes": s.sos_ack_minutes,
                    "assignment_target_minutes": int(catalog.ASSIGNMENT_TARGET.total_seconds() // 60)})
    if department == "D11":
        sla["kyc_decision_hours"] = int(catalog.KYC_SLA.total_seconds() // 3600)
    if department == "D7":
        sla["reconciliation_gap_days"] = 1
    return {"department": department, "name": DEPARTMENTS[department][0], "status": DEPARTMENTS[department][1],
            "queue_kinds": [{"kind": k.code, "label": k.label, "claim_roles": sorted(r.value for r in k.claim_roles),
                             "head_may_claim": True, "two_person": k.two_person}
                            for k in catalog.kinds_of(department)],
            "sla": sla, "handoff_states": ["sent", "accepted", "done", "returned"],
            "staff_department_scoping": str(s.staff_department_scoping), "editable": False}


# --- claim / release / reassign ---------------------------------------------------------------------------------------


def _open_item(db: Session, request: Request, now: datetime, kind: str, ref: str) -> Item:
    if kind not in KINDS:
        raise _fail(ErrorCode.NOT_FOUND, "No such queue item kind.", "kind_unknown")
    item = catalog.find_item(db, now, request.app.state.settings, kind, ref)
    if item is None:
        raise _fail(ErrorCode.NOT_FOUND, "This item is not open in any queue.", "item_not_open")
    return item


def _current(db: Session, kind: str, ref: str) -> str | None:
    if kind == "ticket":
        return db.scalar(select(SupportTicket.assignee_id).where(SupportTicket.id == ref)
                         .execution_options(populate_existing=True))
    return db.scalar(select(WorkItemAssignment.assignee_id).where(
        WorkItemAssignment.item_kind == kind, WorkItemAssignment.item_ref == ref)
        .execution_options(populate_existing=True))


def _row(db: Session, kind: str, ref: str) -> WorkItemAssignment | None:
    return db.scalar(select(WorkItemAssignment).where(WorkItemAssignment.item_kind == kind,
                                                      WorkItemAssignment.item_ref == ref)
                     .execution_options(populate_existing=True))


def _cas(db: Session, item: Item, *, expect: str | None, to: str | None, actor: str, now: datetime) -> bool:
    """Set the assignee to `to` only if it is `expect` now. True when this call changed it."""
    if item.kind == "ticket":
        cond = SupportTicket.assignee_id.is_(None) if expect is None else SupportTicket.assignee_id == expect
        result = db.execute(update(SupportTicket).where(SupportTicket.id == item.ref, cond)
                            .values(assignee_id=to, updated_at=now).execution_options(synchronize_session=False))
        return bool(result.rowcount)
    if expect is None and _row(db, item.kind, item.ref) is None:
        try:
            with db.begin_nested():
                db.add(WorkItemAssignment(item_kind=item.kind, item_ref=item.ref, department=item.department,
                                          assignee_id=to, version=1, claimed_at=now if to else None,
                                          updated_by=actor, updated_at=now))
                db.flush()
            return True
        except IntegrityError:  # someone else inserted the row first: fall through to the compare-and-set
            pass
    cond = WorkItemAssignment.assignee_id.is_(None) if expect is None else WorkItemAssignment.assignee_id == expect
    result = db.execute(update(WorkItemAssignment).where(
        WorkItemAssignment.item_kind == item.kind, WorkItemAssignment.item_ref == item.ref, cond).values(
        assignee_id=to, version=WorkItemAssignment.version + 1, claimed_at=now if to else None, updated_by=actor,
        updated_at=now).execution_options(synchronize_session=False))
    return bool(result.rowcount)


def _result(db: Session, item: Item, actor: StaffActor, now: datetime, changed: bool) -> dict[str, Any]:
    assigned = _assignments(db, [item])
    a = assigned.get((item.kind, item.ref))
    names = _names(db, {a["assignee_id"]} if a and a["assignee_id"] else set())
    return {**_view_item(item, a, names, actor, now), "changed": changed}


def _subject(item: Item) -> str:
    return f"{item.kind}:{item.ref}"


@router.post("/work-items/{kind}/{ref}/claim")
def claim(kind: Annotated[str, PathParam(max_length=32)], ref: Ref, request: Request, actor: AnyStaff, db: DbSession,
          now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        item = _open_item(db, request, now, kind, ref)
        if not may_claim(actor, item):
            raise _fail(ErrorCode.FORBIDDEN, "You may claim only work of your own department and role.",
                        "department_scope", department=item.department)
        if item.proposer is not None and item.proposer == actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "The proposer never works on the approval of the same item.",
                        "two_person_rule")
        if not _cas(db, item, expect=None, to=actor.subject, actor=actor.subject, now=now):
            holder = _current(db, kind, ref)
            if holder == actor.subject:
                return _result(db, item, actor, now, changed=False)
            raise _fail(ErrorCode.CONFLICT, "Someone else is already working on this item.", "already_claimed",
                        assignee_id=holder, assignee_name=_names(db, {holder or ""}).get(holder or ""))
        audit(db, kind="work_item.claimed", actor=actor.subject, subject=_subject(item), now=now, roles=_roles(actor),
              department=item.department, before={"assignee_id": None}, after={"assignee_id": actor.subject})
        db.flush()
        return _result(db, item, actor, now, changed=True)


@router.post("/work-items/{kind}/{ref}/release")
def release(kind: Annotated[str, PathParam(max_length=32)], ref: Ref, request: Request, actor: AnyStaff,
            db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        if kind not in KINDS:
            raise _fail(ErrorCode.NOT_FOUND, "No such queue item kind.", "kind_unknown")
        item = catalog.find_item(db, now, request.app.state.settings, kind, ref)
        if item is None:  # a closed item may still be released (its row stays for the history)
            row = _row(db, kind, ref)
            if row is None:
                raise _fail(ErrorCode.NOT_FOUND, "This item is not open in any queue.", "item_not_open")
            item = Item(kind, ref, row.department, "", row.updated_at, None)
        if not _cas(db, item, expect=actor.subject, to=None, actor=actor.subject, now=now):
            raise _fail(ErrorCode.CONFLICT, "Only the person working on an item releases it.", "not_assignee",
                        assignee_id=_current(db, kind, ref))
        audit(db, kind="work_item.released", actor=actor.subject, subject=_subject(item), now=now,
              roles=_roles(actor), department=item.department, before={"assignee_id": actor.subject},
              after={"assignee_id": None})
        db.flush()
        return _result(db, item, actor, now, changed=True)


class ReassignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assignee_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None
    reason_code: Code
    note: Note | None = None
    expected_assignee_id: Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)] | None = None
    expect_unassigned: bool = False  # with expected_assignee_id absent: true = "only if nobody holds it now"

    @model_validator(mode="after")
    def _other_needs_note(self) -> "ReassignBody":
        if self.reason_code == "other" and not self.note:
            raise ValueError("note is required when reason_code is other")
        return self


def staff_scope(db: Session, staff_id: str, scoping: str) -> tuple[frozenset[R], set[str]]:
    """The effective roles and headed departments of one staff member (the roster rules)."""
    row = next((m for m in _roster(db, scoping) if m["staff_id"] == staff_id), None)
    if row is None:
        return frozenset(), set()
    return row["roles"], row["head_of"]


@router.post("/work-items/{kind}/{ref}/reassign")
def reassign(kind: Annotated[str, PathParam(max_length=32)], ref: Ref, body: ReassignBody, request: Request,
             actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        item = _open_item(db, request, now, kind, ref)
        if not (heads(actor, item.department) or R.SA in actor.roles):
            raise _fail(ErrorCode.FORBIDDEN, "Only the head of the department reassigns its work.", "department_scope",
                        department=item.department)
        _no_contact(body.note, "note")
        target = body.assignee_id
        if target is not None:
            member = db.get(StaffMember, target)
            if member is None:
                raise _fail(ErrorCode.NOT_FOUND, "Staff member not found.", "staff_unknown")
            if not member.active:
                raise _fail(ErrorCode.CONFLICT, "This staff member is inactive.", "staff_inactive")
            roles, headed = staff_scope(db, target, str(request.app.state.settings.staff_department_scoping))
            if not (roles & KINDS[kind].claim_roles or (R.DH in roles and item.department in headed)):
                raise _fail(ErrorCode.VALIDATION, "This person may not work on this kind of item.",
                            "assignee_not_eligible")
            if item.proposer is not None and item.proposer == target:
                raise _fail(ErrorCode.FORBIDDEN, "The proposer never works on the approval of the same item.",
                            "two_person_rule")
        before = _current(db, kind, ref)
        if body.expected_assignee_id is not None or body.expect_unassigned:
            if before != (body.expected_assignee_id or None):
                raise _fail(ErrorCode.CONFLICT, "The item changed hands since you loaded it.", "assignment_changed",
                            assignee_id=before)
        if before == target:
            return _result(db, item, actor, now, changed=False)
        if not _cas(db, item, expect=before, to=target, actor=actor.subject, now=now):
            raise _fail(ErrorCode.CONFLICT, "The item changed hands since you loaded it.", "assignment_changed",
                        assignee_id=_current(db, kind, ref))
        audit(db, kind="work_item.reassigned", actor=actor.subject, subject=_subject(item), now=now,
              roles=_roles(actor), department=item.department, reason_code=body.reason_code,
              before={"assignee_id": before}, after={"assignee_id": target, "note": body.note})
        db.flush()
        return _result(db, item, actor, now, changed=True)


# --- handoffs ---------------------------------------------------------------------------------------------------------


def _handoff(h: DepartmentHandoff, names: dict[str, str]) -> dict[str, Any]:
    return {"id": f"ho-{h.id}", "from_department": h.from_department, "to_department": h.to_department,
            "flow": f"{h.from_department} -> {h.to_department}", "item_type": h.item_type, "item_ref": h.item_ref,
            "note": h.note, "state": h.state, "created_by": h.created_by, "created_by_name": names.get(h.created_by),
            "created_at": _iso(h.created_at), "accepted_by": h.accepted_by,
            "accepted_by_name": names.get(h.accepted_by or ""), "accepted_at": _iso(h.accepted_at),
            "done_by": h.done_by, "done_at": _iso(h.done_at), "done_note": h.done_note, "returned_by": h.returned_by,
            "returned_at": _iso(h.returned_at), "return_reason_code": h.return_reason_code,
            "return_note": h.return_note, "updated_at": _iso(h.updated_at)}


def _one(db: Session, h: DepartmentHandoff) -> dict[str, Any]:
    return _handoff(h, _names(db, {h.created_by, h.accepted_by or ""}))


class HandoffBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_department: DeptBody
    to_department: DeptBody
    item_type: Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,32}$")] | None = None
    item_ref: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")] | None = None
    note: Note


@router.post("/handoffs", status_code=201)
def send_handoff(body: HandoffBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        if body.from_department == body.to_department:
            raise _fail(ErrorCode.VALIDATION, "A handoff goes to another department.", "same_department")
        if not may_act_for(actor, body.from_department):
            raise _fail(ErrorCode.FORBIDDEN, "You may hand off only from your own department.", "department_scope",
                        department=body.from_department)
        if (body.item_type is None) != (body.item_ref is None):
            raise _fail(ErrorCode.VALIDATION, "item_type and item_ref go together.", "item_pair")
        if body.item_type is not None and body.item_type not in catalog.HANDOFF_ITEM_TYPES:
            raise _fail(ErrorCode.VALIDATION, "Unknown item type.", "item_type_invalid")
        _no_contact(body.note, "note")
        if body.item_type is not None:
            open_one = db.scalar(select(DepartmentHandoff).where(
                DepartmentHandoff.to_department == body.to_department, DepartmentHandoff.item_type == body.item_type,
                DepartmentHandoff.item_ref == body.item_ref, DepartmentHandoff.state.in_(("sent", "accepted"))))
            if open_one is not None:
                raise _fail(ErrorCode.CONFLICT, "This item already has an open handoff to that department.",
                            "handoff_open", handoff_id=f"ho-{open_one.id}")
        h = DepartmentHandoff(from_department=body.from_department, to_department=body.to_department,
                              item_type=body.item_type, item_ref=body.item_ref, note=body.note, state="sent",
                              created_by=actor.subject, created_at=now, updated_at=now)
        db.add(h)
        db.flush()
        audit(db, kind="handoff.sent", actor=actor.subject, subject=f"handoff:ho-{h.id}", now=now,
              roles=_roles(actor), department=body.from_department,
              after={"from": body.from_department, "to": body.to_department, "item_type": body.item_type,
                     "item_ref": body.item_ref})
        return _one(db, h)


@router.get("/departments/{department}/handoffs")
def inbox(department: Dept, actor: AnyStaff, db: DbSession,
          direction: Literal["in", "out", "all"] = "in",
          state: Literal["sent", "accepted", "done", "returned"] | None = None,
          limit: Annotated[int, Query(ge=1, le=100)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _viewer(actor, department)
    where = {"in": DepartmentHandoff.to_department == department,
             "out": DepartmentHandoff.from_department == department,
             "all": or_(DepartmentHandoff.to_department == department,
                        DepartmentHandoff.from_department == department)}[direction]
    query = select(DepartmentHandoff).where(where)
    if state is not None:
        query = query.where(DepartmentHandoff.state == state)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    counts = dict(db.execute(select(DepartmentHandoff.state, func.count()).where(where)
                             .group_by(DepartmentHandoff.state)).all())
    page = list(db.scalars(query.order_by(DepartmentHandoff.created_at.desc(), DepartmentHandoff.id.desc())
                           .limit(limit).offset(offset)))
    names = _names(db, {h.created_by for h in page} | {h.accepted_by or "" for h in page})
    return {"department": department, "direction": direction,
            "counts": {s: int(counts.get(s, 0)) for s in ("sent", "accepted", "done", "returned")},
            "items": [_handoff(h, names) for h in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


def _load_handoff(db: Session, handoff_id: str) -> DepartmentHandoff:
    raw = handoff_id[3:] if handoff_id.startswith("ho-") else ""
    h = db.get(DepartmentHandoff, int(raw), with_for_update=True) if raw.isdigit() else None
    if h is None:
        raise _fail(ErrorCode.NOT_FOUND, "No such handoff.", "handoff_unknown")
    return h


def _receiver(actor: StaffActor, h: DepartmentHandoff) -> None:
    if not may_act_for(actor, h.to_department):
        raise _fail(ErrorCode.FORBIDDEN, "Only the receiving department acts on a handoff.", "department_scope",
                    department=h.to_department)
    if h.created_by == actor.subject:
        raise _fail(ErrorCode.FORBIDDEN, "The sender does not accept or return their own handoff.", "own_handoff")


def _state(h: DepartmentHandoff, *allowed: str) -> None:
    if h.state not in allowed:
        raise _fail(ErrorCode.CONFLICT, f"This handoff is {h.state}.", "handoff_state", state=h.state)


HandoffId = Annotated[str, PathParam(pattern=r"^ho-\d{1,12}$")]


@router.post("/handoffs/{handoff_id}/accept")
def accept_handoff(handoff_id: HandoffId, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        h = _load_handoff(db, handoff_id)
        _receiver(actor, h)
        _state(h, "sent")
        h.state, h.accepted_by, h.accepted_at, h.updated_at = "accepted", actor.subject, now, now
        db.flush()
        audit(db, kind="handoff.accepted", actor=actor.subject, subject=f"handoff:{handoff_id}", now=now,
              roles=_roles(actor), department=h.to_department, before={"state": "sent"}, after={"state": "accepted"})
        return _one(db, h)


class DoneBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Note | None = None


@router.post("/handoffs/{handoff_id}/done")
def done_handoff(handoff_id: HandoffId, body: DoneBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        h = _load_handoff(db, handoff_id)
        _state(h, "accepted")
        if not (h.accepted_by == actor.subject or heads(actor, h.to_department) or R.SA in actor.roles):
            raise _fail(ErrorCode.FORBIDDEN, "The person who accepted it, the head or SA closes a handoff.",
                        "not_handler")
        _no_contact(body.note, "note")
        h.state, h.done_by, h.done_at, h.done_note, h.updated_at = "done", actor.subject, now, body.note, now
        db.flush()
        audit(db, kind="handoff.done", actor=actor.subject, subject=f"handoff:{handoff_id}", now=now,
              roles=_roles(actor), department=h.to_department, before={"state": "accepted"},
              after={"state": "done", "note": body.note})
        return _one(db, h)


class ReturnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None

    @model_validator(mode="after")
    def _other_needs_note(self) -> "ReturnBody":
        if self.reason_code == "other" and not self.note:
            raise ValueError("note is required when reason_code is other")
        return self


@router.post("/handoffs/{handoff_id}/return")
def return_handoff(handoff_id: HandoffId, body: ReturnBody, actor: AnyStaff, db: DbSession,
                   now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        h = _load_handoff(db, handoff_id)
        _receiver(actor, h)
        _state(h, "sent", "accepted")
        _no_contact(body.note, "note")
        before = h.state
        h.state, h.returned_by, h.returned_at, h.updated_at = "returned", actor.subject, now, now
        h.return_reason_code, h.return_note = body.reason_code, body.note
        db.flush()
        audit(db, kind="handoff.returned", actor=actor.subject, subject=f"handoff:{handoff_id}", now=now,
              roles=_roles(actor), department=h.to_department, reason_code=body.reason_code,
              before={"state": before}, after={"state": "returned", "note": body.note})
        return _one(db, h)

