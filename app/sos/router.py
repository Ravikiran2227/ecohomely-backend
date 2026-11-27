"""T2-M5: SOS routes (contract S14). Mounted only with INSTANT_SOS_ENABLED=true.

    POST /api/v1/customer/jobs/{job_id}/sos   {latitude?, longitude?, note?}   E-100 customer (own job)
    POST /api/v1/worker/jobs/{job_id}/sos     {latitude?, longitude?, note?}   E-101 the assigned partner
    GET  /api/v1/operations/sos?status=, GET .../{sos-n}                        E-103 view: CS, IO, DH (D4), OC
    POST /api/v1/operations/sos/{sos-n}/status {status: acknowledged|closed, reason_code}   acknowledge: IO, SA,
         DH (D4), OC; close: IO, SA, DH (D4) only (H7, handover v1.27 §10K)
    POST /api/v1/operations/sos/{sos-n}/notes  {body}                                       act: IO, DH (D4), OC
    POST /api/v1/operations/jobs/{job_id}/contact-reveal {party: customer|partner, reason_code}   E-105

E-103 has its own paths until `/operations/incidents?type=sos` delegates (CR-T2-13). E-104: an `sos` alert on the
Operations alert board; acknowledging it there acknowledges the SOS (only by an SOS acknowledger, H7; silencing the
`sos_open_too_long` escalation needs a closer). Answers: E-100/E-101
201 (200 for a repeat within 60 s) `{sos_id, show_emergency_number: "112", ops_line_notified}`; 409 `job_not_active`;
429 `rate_limited` (recorded). Status: 403 `role_required` (the legacy `operations` role; OC closing, H7) /
`department_scope`. E-105: 403 `reveal_not_allowed` (audited), 422 `reason_required`; 200 `{job_id, party, phone,
grant_id, granted_at, expires_at, reused, sos_id}` (H5: the same grant inside its window, never extended; the console
hides the number at `expires_at`)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.audit.service import record
from app.auth.dev_actors import STAFF_REALM, _realm, access_logger, staff_principal
from app.auth.staff_roles import StaffActor, acts_as_head_of, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.identity import CurrentCustomer
from app.customers.models import Customer
from app.jobs.models import Job
from app.sos import service
from app.sos.models import Reporter, SosStatus
from app.staff.departments import scoped_principal_roles
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.models import Worker

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Item = Annotated[str, StringConstraints(max_length=32)]
Viewer = Annotated[StaffActor, Depends(require_staff_role(R.CS, R.IO, R.DH, R.OC))]
Responder = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH, R.OC))]  # notes (unchanged)
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*R))]
_bearer = HTTPBearer(auto_error=False)


def _sos_responder(request: Request,
                   credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> StaffActor:
    """H7 (handover v1.27 §10K): acknowledge an SOS: IO, SA, a DH who heads D4, or OC; close it: IO, SA or the D4
    DH only (checked in `change_status`). By the person's OWN grants: unlike `require_staff_role`, the legacy
    `operations` role is NOT read as IO here, so it does neither."""
    if _realm(request) != STAFF_REALM:  # fail closed: never reachable through another realm
        raise ApiError(ErrorCode.UNAVAILABLE, "This route has no identity realm.")
    principal = staff_principal(request, credentials)
    scoped = scoped_principal_roles(request.app.state, principal)
    own = frozenset(R(r) for r in scoped.roles)
    values = frozenset(r.value for r in own)
    if not values & (service.RESPONDER_ROLES | {service.RESPONDER_DH} | service.ACKNOWLEDGE_ONLY_ROLES):
        access_logger.warning("Role denied: principal=staff:%s required=io/sa/dh(D4)/oc %s %s", principal.staff_id,
                              request.method, request.url.path)
        raise ApiError(ErrorCode.FORBIDDEN, "Your role is not allowed to do this.", details={"reason": "role_required"})
    actor = StaffActor(subject=principal.staff_id, roles=own, head_of=scoped.head_of,
                       scoping=str(request.app.state.settings.staff_department_scoping))
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO, R.SA, R.OC}))  # 403 department_scope for another DH
    return actor


def _head_of(actor: StaffActor) -> frozenset[str]:
    return frozenset(str(getattr(d, "value", d)) for d in actor.head_of)


SosResponder = Annotated[StaffActor, Depends(_sos_responder)]

customer_router = APIRouter(prefix="/customer/jobs", tags=["sos"])
worker_router = APIRouter(prefix="/worker/jobs", tags=["sos"])
operations_router = APIRouter(prefix="/operations", tags=["sos"])


class SosBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    note: Note | None = None


class StatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["acknowledged", "closed"]
    reason_code: Reason | None = None


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class RevealBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    party: Literal["customer", "partner"]
    reason_code: Reason | None = None


def _roles(actor: StaffActor) -> frozenset[str]:
    return frozenset(r.value for r in actor.roles)


def _job(db: DbSession, job_id: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.", details={"reason": "job_unknown"})
    return job


def _raise(db: DbSession, job: Job, reporter: Reporter, reporter_id: str, body: SosBody, now: Any, response: Response,
           settings: Any) -> dict[str, Any]:
    try:
        alert, replayed, notified = service.raise_sos(
            db, job=job, reporter=reporter, reporter_id=reporter_id, latitude=body.latitude, longitude=body.longitude,
            note=body.note, now=now, ops_line_phone=(settings.sos_ops_line_phone or "").strip() or None)
    except service.RateLimited as limited:
        db.commit()  # contract E-100: the SOS above the limit is still recorded
        raise ApiError(ErrorCode.RATE_LIMITED, "Too many SOS requests; Operations already have your SOS.",
                       details={"reason": "rate_limited", "sos_id": service.sos_id(limited.alert),
                                "show_emergency_number": "112"}, headers={"Retry-After": "60"}) from None
    response.status_code = 200 if replayed else 201
    return {"sos_id": service.sos_id(alert), "show_emergency_number": "112", "ops_line_notified": notified}


@customer_router.post("/{job_id}/sos", status_code=201)
def customer_sos(job_id: str, body: SosBody, request: Request, customer: CurrentCustomer, db: DbSession, now: Now,
                 response: Response) -> dict[str, Any]:
    job = db.get(Job, job_id)
    if job is None or job.customer_id != customer.id:  # never reveal another customer's job
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.", details={"reason": "job_unknown"})
    return _raise(db, job, Reporter.CUSTOMER, customer.id, body, now, response, request.app.state.settings)


@worker_router.post("/{job_id}/sos", status_code=201)
def worker_sos(job_id: str, body: SosBody, request: Request, worker: CurrentWorkerRecord, db: DbSession, now: Now,
               response: Response) -> dict[str, Any]:
    job = db.get(Job, job_id)
    if job is None or job.assigned_worker_id != worker.id:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.", details={"reason": "job_unknown"})
    return _raise(db, job, Reporter.WORKER, worker.id, body, now, response, request.app.state.settings)


def _view(actor: StaffActor) -> None:
    ensure_head_of(actor, Department.D4, unless=frozenset({R.CS, R.IO, R.OC}))


def _act(actor: StaffActor) -> None:
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO, R.OC}))


@operations_router.get("/sos")
def list_sos(actor: Viewer, db: DbSession, status: SosStatus | None = None,
             limit: Annotated[int, Query(ge=1, le=100)] = 50,
             offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    _view(actor)
    return service.listing(db, status=status, limit=limit, offset=offset)


@operations_router.get("/sos/{item}")
def get_sos(item: Item, actor: Viewer, db: DbSession) -> dict[str, Any]:
    _view(actor)
    return service.item(db, service.load(db, item), notes=True)


@operations_router.post("/sos/{item}/status")
def change_status(item: Item, body: StatusBody, actor: SosResponder, db: DbSession, now: Now) -> dict[str, Any]:
    action = service.ACKNOWLEDGE if body.status == "acknowledged" else service.CLOSE
    if not service.is_responder(_roles(actor), _head_of(actor), action=action):  # H7 §10K: OC acknowledges only
        raise ApiError(ErrorCode.FORBIDDEN, "Only Instant Ops, a super admin or the Instant Ops head may close an SOS.",
                       details={"reason": "role_required"})
    alert = service.load(db, item, lock=True)  # H7: the role and department checks ran in `_sos_responder`
    if body.status == "acknowledged":
        service.acknowledge(db, alert, actor=actor.subject, now=now, roles=_roles(actor))
    else:
        service.close(db, alert, actor=actor.subject, reason_code=body.reason_code, now=now, roles=_roles(actor))
    return service.item(db, alert, notes=True)


@operations_router.post("/sos/{item}/notes", status_code=201)
def add_note(item: Item, body: NoteBody, actor: Responder, db: DbSession, now: Now) -> dict[str, Any]:
    _act(actor)
    alert = service.load(db, item)
    service.add_note(db, alert, actor=actor.subject, body=body.body, now=now)
    return service.item(db, alert, notes=True)


@operations_router.post("/jobs/{job_id}/contact-reveal")
def contact_reveal(job_id: str, body: RevealBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    roles = _roles(actor)
    if R.DH.value in roles and not acts_as_head_of(actor, Department.D4):
        roles = roles - {R.DH.value}  # a DH reveals only for the department they head (D4)
    job = _job(db, job_id)
    audit = {"kind": "contact.revealed", "actor": actor.subject, "roles": _roles(actor), "subject": f"job:{job.id}",
             "now": now, "department": service.DEPARTMENT, "reason_code": body.reason_code}
    if not body.reason_code:
        raise ApiError(ErrorCode.VALIDATION, "A reveal needs a reason_code.", details={"reason": "reason_required"})
    problem = service.reveal_problem(db, job, party=body.party, roles=roles)
    if problem is not None:
        record(db, **{**audit, "kind": "contact.reveal_refused"}, after={"party": body.party, "why": problem})
        db.commit()  # contract E-105: a refused reveal is logged too
        raise ApiError(ErrorCode.FORBIDDEN, "This contact cannot be revealed now.",
                       details={"reason": "reveal_not_allowed"})
    if body.party == "customer":
        customer = db.get(Customer, job.customer_id) if job.customer_id else None
        phone = customer.phone_e164 if customer else None
    else:
        worker = db.get(Worker, job.assigned_worker_id) if job.assigned_worker_id else None
        phone = worker.phone if worker else None
    if not phone:
        raise ApiError(ErrorCode.CONFLICT, "No phone number is on record.", details={"reason": "contact_unavailable"})
    # H5: a stored grant; inside its window the same grant is served (not extended), else a new one with this reason.
    grant, reused = service.grant_reveal(db, job, party=body.party, actor=actor.subject, reason_code=body.reason_code,
                                         now=now)
    sos = f"{service.PREFIX}{grant.sos_id}" if grant.sos_id is not None else None
    expires_at = service._utc(grant.expires_at).isoformat()
    record(db, **{**audit, "kind": "contact.reveal_reused" if reused else "contact.revealed"},
           after={"party": body.party, "grant_id": service.grant_id(grant), "sos_id": sos, "expires_at": expires_at,
                  "grant_reason": grant.reason_code})  # never the phone itself
    return {"job_id": job.id, "party": body.party, "phone": phone, "grant_id": service.grant_id(grant),
            "granted_at": service._utc(grant.granted_at).isoformat(), "expires_at": expires_at, "reused": reused,
            "sos_id": sos}
