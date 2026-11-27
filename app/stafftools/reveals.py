"""S1-T6 (PROPOSED contract R1 section 7; ADM-MSK-001; P4 note 11; handover H6): scoped contact reveals.

    POST /operations/reveals        {party, subject_id, context{kind, ref}, reason_code, note?}         E-165
    GET  /operations/reveal-grants?actor=&subject_id=&from=&to=&limit=&offset=                         E-166

Context table (who / valid while):
- customer `sos` (ref `sos-<n>`): CS, IO, DH, OC; SOS live. partner `sos`: IO, DH(D4), CS, OC; SOS live.
- partner `job` (ref job id): IO, DH(D4); the partner's job active (assigned .. quality passed).
- partner `verification_case` (ref = subject_id = worker application id): PM, VO; application submitted / under review.
- customer `booking` (BO), `deletion_case` / `verification_case` (CM): 409 `context_unverifiable` (no server record in 05
  yet: Regular read model, deletion cases). Fail closed.
A grant lasts REVEAL_GRANT_MAX_MINUTES (120) at most; a repeat inside it reuses it (never extended) and the context is
re-checked on every call, so a closed SOS or a finished job stops the reveal at once. The phone is never stored; every
reveal (new or reused) is audited `contact.revealed` without the number. E-166 lists these grants and the E-105 SOS
grants (`contact_reveal_grants`) together, never with a phone."""

from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.jobs.models import Job
from app.onboarding.models import WorkerApplication
from app.reconciliation.service import _aware, day_window
from app.service_area.router import _refusals_roll_back
from app.sos.models import LIVE, ContactRevealGrant, SosAlert
from app.sos.service import ACTIVE_FOR_PARTNER_CONTACT, PREFIX
from app.staff.models import Department, StaffDepartmentAssignment
from app.staff.models import StaffRole as R
from app.stafftools.models import RevealGrant
from app.workers.dependencies import DbSession
from app.workers.models import Worker

REASONS = frozenset({"contact_about_job", "safety_check", "verification_call", "deletion_identity_check", "other"})
OPEN_APPLICATION = ("submitted", "under_review")
D4 = Department.D4
# (party, kind) -> (roles that pass outright, departments whose head passes)
WHO: dict[tuple[str, str], tuple[frozenset[R], tuple[Department, ...] | None]] = {
    ("customer", "sos"): (frozenset({R.CS, R.IO, R.OC, R.DH}), None),  # as E-105: any department head
    ("partner", "sos"): (frozenset({R.IO, R.CS, R.OC}), (D4,)),
    ("partner", "job"): (frozenset({R.IO}), (D4,)),
    ("partner", "verification_case"): (frozenset({R.PM, R.VO}), None),
    ("customer", "booking"): (frozenset({R.BO}), None),
    ("customer", "deletion_case"): (frozenset({R.CM}), None),
    ("customer", "verification_case"): (frozenset({R.CM}), None),
}
UNVERIFIABLE = {("customer", "booking"), ("customer", "deletion_case"), ("customer", "verification_case")}

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).isoformat()


def _fail(code: ErrorCode, message: str, reason: str) -> ApiError:
    return ApiError(code, message, details={"reason": reason})


class Context(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["sos", "job", "booking", "deletion_case", "verification_case"]
    ref: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class RevealBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    party: Literal["customer", "partner"]
    subject_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    context: Context
    reason_code: Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)] | None = None
    note: Text | None = None


def _allowed(actor: StaffActor, party: str, kind: str) -> bool:
    rule = WHO.get((party, kind))
    if rule is None:
        return False
    roles, heads = rule
    if actor.roles & (roles - {R.DH}):
        return True
    if R.DH in roles and R.DH in actor.roles:
        return True
    return bool(heads) and R.DH in actor.roles and any(acts_as_head_of(actor, d) for d in heads)


def _job_phone(db: Session, job: Job, party: str, subject_id: str) -> str | None:
    if party == "customer":
        if job.customer_id != subject_id:
            raise _fail(ErrorCode.NOT_FOUND, "That person is not part of this context.", "subject_unknown")
        return db.scalar(select(Customer.phone_e164).where(Customer.id == subject_id))
    if job.assigned_worker_id != subject_id:
        raise _fail(ErrorCode.NOT_FOUND, "That person is not part of this context.", "subject_unknown")
    return db.scalar(select(Worker.phone).where(Worker.id == subject_id))


def _resolve(db: Session, party: str, kind: str, ref: str, subject_id: str) -> tuple[str | None, str | None]:
    """(phone, job_id) when the context is active on the server now; else 404 / 409."""
    if kind == "sos":
        number = ref[len(PREFIX):] if ref.startswith(PREFIX) else ""
        alert = db.get(SosAlert, int(number)) if number.isdigit() else None
        if alert is None:
            raise _fail(ErrorCode.NOT_FOUND, "Context not found.", "context_unknown")
        if alert.status not in LIVE:
            raise _fail(ErrorCode.CONFLICT, "That SOS is no longer active.", "context_not_active")
        job = db.get(Job, alert.job_id)
        return _job_phone(db, job, party, subject_id), alert.job_id
    if kind == "job":
        job = db.get(Job, ref)
        if job is None:
            raise _fail(ErrorCode.NOT_FOUND, "Context not found.", "context_unknown")
        if job.status not in ACTIVE_FOR_PARTNER_CONTACT:
            raise _fail(ErrorCode.CONFLICT, "That job is not active.", "context_not_active")
        return _job_phone(db, job, party, subject_id), job.id
    application = db.get(WorkerApplication, ref)  # partner verification_case
    if application is None:
        raise _fail(ErrorCode.NOT_FOUND, "Context not found.", "context_unknown")
    if application.id != subject_id:
        raise _fail(ErrorCode.NOT_FOUND, "That person is not part of this context.", "subject_unknown")
    if application.status not in OPEN_APPLICATION:
        raise _fail(ErrorCode.CONFLICT, "That application is closed.", "context_not_active")
    return application.phone, None


def grant_view(grant: RevealGrant, phone: str | None, reused: bool) -> dict[str, Any]:
    out = {"grant_id": f"rg-{grant.id}", "party": grant.party, "subject_id": grant.subject_id,
           "granted_at": _iso(grant.granted_at), "expires_at": _iso(grant.expires_at), "reused": reused,
           "context": {"kind": grant.context_kind, "ref": grant.context_ref}}
    if phone is not None:
        out["phone"] = phone
    return out


@router.post("/reveals")
def reveal(body: RevealBody, request: Request, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    party, kind, ref = body.party, body.context.kind, body.context.ref
    if not body.reason_code:
        raise _fail(ErrorCode.VALIDATION, "A reason_code is required.", "reason_required")
    if body.reason_code not in REASONS:
        raise _fail(ErrorCode.VALIDATION, "Unknown reason_code.", "reason_invalid")
    if body.reason_code == "other" and not body.note:
        raise _fail(ErrorCode.VALIDATION, "A note is required for the reason `other`.", "note_required")
    if (party, kind) not in WHO:
        raise _fail(ErrorCode.VALIDATION, "This context does not exist for that party.", "context_invalid")
    if not _allowed(actor, party, kind):
        raise _fail(ErrorCode.FORBIDDEN, "Your role is not allowed to do this.", "role_required")
    if (party, kind) in UNVERIFIABLE:
        raise _fail(ErrorCode.CONFLICT, "This context cannot be checked on the server yet.", "context_unverifiable")
    with _refusals_roll_back(db):
        phone, job_id = _resolve(db, party, kind, ref, body.subject_id)
        if not phone:
            raise _fail(ErrorCode.CONFLICT, "No contact number is on record.", "contact_unavailable")
        grant = db.scalar(select(RevealGrant).where(
            RevealGrant.actor == actor.subject, RevealGrant.party == party, RevealGrant.subject_id == body.subject_id,
            RevealGrant.context_kind == kind, RevealGrant.context_ref == ref, RevealGrant.expires_at > now)
            .order_by(RevealGrant.id.desc()).limit(1))
        reused = grant is not None
        if grant is None:
            minutes = request.app.state.settings.reveal_grant_max_minutes
            grant = RevealGrant(party=party, subject_id=body.subject_id, context_kind=kind, context_ref=ref,
                                job_id=job_id, actor=actor.subject, reason_code=body.reason_code, note=body.note,
                                granted_at=now, expires_at=now + timedelta(minutes=minutes))
            db.add(grant)
            db.flush()
        audit(db, kind="contact.revealed", actor=actor.subject, subject=f"rg-{grant.id}", now=now,
              roles=tuple(sorted(r.value for r in actor.roles)), reason_code=body.reason_code,
              after={"party": party, "subject_id": body.subject_id, "context": {"kind": kind, "ref": ref},
                     "reused": reused})
    return grant_view(grant, phone, reused)


@router.get("/reveal-grants")
def reveal_grants(actor: Annotated[StaffActor, Depends(require_staff_role(R.AU, R.SA, R.DH))], db: DbSession,
                  actor_filter: Annotated[str | None, Query(alias="actor", max_length=128)] = None,
                  subject_id: Annotated[str | None, Query(max_length=64)] = None,
                  from_: Annotated[date | None, Query(alias="from")] = None,
                  to: Annotated[date | None, Query()] = None,
                  limit: Annotated[int, Query(ge=1, le=100)] = 50,
                  offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """E-166: E-165 grants and E-105 SOS grants in one list (no phone). A DH sees grants made by staff of the
    departments they head; AU and SA see all."""
    start = day_window(from_)[0] if from_ is not None else None
    end = day_window(to)[1] if to is not None else None
    items: list[dict[str, Any]] = []
    for g in db.scalars(select(RevealGrant)):
        items.append({**grant_view(g, None, False), "source": "reveal", "actor": g.actor,
                      "reason_code": g.reason_code})
    jobs = {}
    sos_grants = list(db.scalars(select(ContactRevealGrant)))
    if sos_grants:
        jobs = {j.id: j for j in db.scalars(select(Job).where(Job.id.in_({g.job_id for g in sos_grants})))}
    for g in sos_grants:
        job = jobs.get(g.job_id)
        subject = None if job is None else (job.customer_id if g.party == "customer" else job.assigned_worker_id)
        items.append({"grant_id": f"crg-{g.id}", "party": g.party, "subject_id": subject,
                      "granted_at": _iso(g.granted_at), "expires_at": _iso(g.expires_at),
                      "context": {"kind": "sos" if g.sos_id is not None else "job",
                                  "ref": f"{PREFIX}{g.sos_id}" if g.sos_id is not None else g.job_id},
                      "source": "sos_e105", "actor": g.actor, "reason_code": g.reason_code})
    if not actor.roles & {R.AU, R.SA}:  # a DH: staff assigned to a department they head, or holding its role
        from app.reconciliation.kpis import ROLE_DEPARTMENTS
        from app.staff.models import StaffRoleGrant

        heads = {d.value for d in Department if acts_as_head_of(actor, d)}
        roles = [r.value for r, depts in ROLE_DEPARTMENTS.items() if len(depts) == 1 and depts & heads]
        staff = set(db.scalars(select(StaffDepartmentAssignment.staff_id).where(
            StaffDepartmentAssignment.department.in_(sorted(heads)))))
        staff |= set(db.scalars(select(StaffRoleGrant.staff_id).where(StaffRoleGrant.role.in_(roles))))
        items = [i for i in items if i["actor"] in staff]
    if actor_filter is not None:
        items = [i for i in items if i["actor"] == actor_filter]
    if subject_id is not None:
        items = [i for i in items if i["subject_id"] == subject_id]
    if start is not None:
        items = [i for i in items if i["granted_at"] >= _iso(start)]
    if end is not None:
        items = [i for i in items if i["granted_at"] < _iso(end)]
    items.sort(key=lambda i: (i["granted_at"], i["grant_id"]), reverse=True)
    return {"items": items[offset:offset + limit], "limit": limit, "offset": offset, "total": len(items),
            "has_more": offset + limit < len(items)}
