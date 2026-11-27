"""S1-T6 console staff tools and contract gaps (CR-B-F1-1, 4, 7, 12, 14, 15). Staff realm; mounted with a staff verifier.

    GET/POST /operations/me/saved-views, DELETE /operations/me/saved-views/{id}   any staff, own views only   F1-14
    PUT/DELETE /operations/presence/{resource}                                    any staff (not audited)     F1-15
    GET  /operations/system-alerts ; POST /operations/system-alerts/{id}/acknowledge      view SA,PA,AU; ack SA,PA F1-4
         (renamed from /system-incidents, project-head decision 19 Nov 2026, CR-T93)
    GET  /operations/flags                                                        PA, SA, AU (values only)    F1-12
    GET  /operations/partners/{id}/availability[/impact?from=&to=]                PM, IO, DH(D2/D4)           F1-7
    POST /operations/partners/{id}/availability/exceptions {from, to, reason_code, note?}
    GET  /operations/customers/{id}/account ; POST …/block, …/restore, …/correct  CM, DH(D1)                  F1-1

Decisions T-122..: an availability exception marks every IST date the window touches as a day off (05 schedules are
per date); a window clashing with the partner's open jobs (± INSTANT_SCHEDULE_CONFLICT_BUFFER_MINUTES) is 409
`schedule_conflict`. A customer block is the 05 `customers.active` flag (bookings refused); disabling the Firebase user
is Functions'. The 24 h phone-change hold lives in Firebase: reported `unknown`, never inferred. Email is not stored in
05 (422 `email_not_in_05`). Flags: boolean switches only (`*_enabled`, `*_enforced`) plus `app_env` and the payment
provider name; never a secret."""

import re
from datetime import date, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path as PathParam, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.audit.models import StaffAuditEvent
from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.jobs.enums import TERMINAL_STATUSES
from app.jobs.models import Job
from app.reconciliation.service import IST, _aware
from app.schedule.models import ScheduleExceptionType
from app.schedule.service import exceptions_for, put_exception, schedule_for
from app.scheduler.models import SchedulerHeartbeat
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department, StaffMember
from app.staff.models import StaffRole as R
from app.stafftools.models import StaffPresence, StaffSavedView, SystemIncidentAck
from app.teams.service import phone_masked
from app.workers.dependencies import DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
VIEWS_LIMIT = 20
PRESENCE_TTL = timedelta(seconds=60)
MAX_WINDOW = timedelta(days=30)
SENSITIVE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+|\d{10,}")


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).isoformat()


def _fail(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def _scope(actor: StaffActor, roles: set[R], heads: tuple[Department, ...]) -> None:
    if actor.roles & roles or any(acts_as_head_of(actor, d) for d in heads):
        return
    raise _fail(ErrorCode.FORBIDDEN, "You may act only for your own department.", "department_scope",
                department="/".join(d.value for d in heads))


# --- CR-B-F1-14 saved views -------------------------------------------------------------------------------------------


class ViewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    screen: str
    name: str
    filters: dict[str, Any]


def _view(row: StaffSavedView) -> dict[str, Any]:
    return {"id": f"sv-{row.id}", "screen": row.screen, "name": row.name, "filters": row.filters,
            "created_at": _iso(row.created_at)}


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [str(value)] if value is not None else []


@router.get("/me/saved-views")
def list_views(actor: AnyStaff, db: DbSession, screen: Annotated[str | None, Query(max_length=64)] = None
               ) -> dict[str, Any]:
    query = select(StaffSavedView).where(StaffSavedView.staff_id == actor.subject)
    if screen is not None:
        query = query.where(StaffSavedView.screen == screen)
    return {"items": [_view(r) for r in db.scalars(query.order_by(StaffSavedView.id))], "limit": VIEWS_LIMIT}


@router.post("/me/saved-views", status_code=201)
def save_view(body: ViewBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    name, screen = body.name.strip(), body.screen.strip()
    if not 1 <= len(name) <= 64:
        raise _fail(ErrorCode.VALIDATION, "A name of 1 to 64 characters is required.", "name_invalid")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", screen):
        raise _fail(ErrorCode.VALIDATION, "Unknown screen.", "screen_invalid")
    if not body.filters:
        raise _fail(ErrorCode.VALIDATION, "A saved view needs at least one filter.", "no_filters")
    if any(SENSITIVE.search(s) for s in _strings(body.filters)):
        raise _fail(ErrorCode.VALIDATION, "Filters may not hold contact data.", "sensitive_filter")
    with _refusals_roll_back(db):
        mine = db.scalar(select(func.count()).select_from(StaffSavedView).where(
            StaffSavedView.staff_id == actor.subject)) or 0
        if mine >= VIEWS_LIMIT:
            raise _fail(ErrorCode.CONFLICT, f"At most {VIEWS_LIMIT} saved views.", "views_limit")
        if db.scalar(select(StaffSavedView.id).where(StaffSavedView.staff_id == actor.subject,
                                                     StaffSavedView.screen == screen,
                                                     StaffSavedView.name_key == name.lower())) is not None:
            raise _fail(ErrorCode.CONFLICT, "A view with this name exists on this screen.", "name_taken")
        row = StaffSavedView(staff_id=actor.subject, screen=screen, name=name, name_key=name.lower(),
                             filters=body.filters, created_at=now)
        db.add(row)
        db.flush()
    return _view(row)


@router.delete("/me/saved-views/{view_id}", status_code=204)
def delete_view(view_id: str, actor: AnyStaff, db: DbSession) -> Response:
    number = view_id.removeprefix("sv-")
    row = db.get(StaffSavedView, int(number)) if number.isdigit() else None
    if row is None or row.staff_id != actor.subject:  # another person's view is "not found"
        raise _fail(ErrorCode.NOT_FOUND, "Saved view not found.", "view_not_found")
    db.delete(row)
    db.flush()
    return Response(status_code=204)


# --- CR-B-F1-15 presence ----------------------------------------------------------------------------------------------

Resource = Annotated[str, PathParam(pattern=r"^[a-z_]{1,32}:[A-Za-z0-9_.-]{1,95}$")]


@router.put("/presence/{resource}")
def heartbeat(resource: Resource, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """Every ~20 s while a record is open: the OTHER staff seen on it in the last 60 s (no contact data)."""
    db.execute(delete(StaffPresence).where(StaffPresence.seen_at < now - PRESENCE_TTL * 10))  # prune stale rows
    row = db.get(StaffPresence, (actor.subject, resource))
    if row is None or _aware(row.seen_at) < now - PRESENCE_TTL:
        name = db.scalar(select(StaffMember.display_name).where(StaffMember.id == actor.subject)) or actor.subject
        if row is None:
            row = StaffPresence(staff_id=actor.subject, resource=resource, display_name=name, since=now, seen_at=now)
            db.add(row)
        else:
            row.since = now
    row.seen_at = now
    db.flush()
    others = db.scalars(select(StaffPresence).where(StaffPresence.resource == resource,
                                                    StaffPresence.staff_id != actor.subject,
                                                    StaffPresence.seen_at >= now - PRESENCE_TTL)
                        .order_by(StaffPresence.since))
    return {"resource": resource, "others": [{"staff_id": o.staff_id, "display_name": o.display_name,
                                              "since": _iso(o.since)} for o in others]}


@router.delete("/presence/{resource}", status_code=204)
def leave(resource: Resource, actor: AnyStaff, db: DbSession) -> Response:
    db.execute(delete(StaffPresence).where(StaffPresence.staff_id == actor.subject, StaffPresence.resource == resource))
    return Response(status_code=204)


# --- CR-B-F1-4 incidents ----------------------------------------------------------------------------------------------


def incidents(db: Session) -> list[dict[str, Any]]:
    """One incident per scheduler task that is failing now; acknowledged when a PA acknowledged this failure run (an
    acknowledgement made at a higher failure count belongs to an earlier run)."""
    out = []
    for beat in db.scalars(select(SchedulerHeartbeat).where(SchedulerHeartbeat.consecutive_failures > 0)
                           .order_by(SchedulerHeartbeat.task)):
        incident_id = f"sched-{beat.task}"
        ack = db.scalar(select(SystemIncidentAck).where(SystemIncidentAck.incident_id == incident_id)
                        .order_by(SystemIncidentAck.id.desc()).limit(1))
        acked = ack is not None and ack.failures_at_ack <= beat.consecutive_failures
        out.append({"incident_id": incident_id, "kind": "scheduler_task_failing", "task": beat.task,
                    "consecutive_failures": beat.consecutive_failures, "last_error_type": beat.last_error_type,
                    "since": _iso(beat.last_started_at), "acknowledged": acked,
                    "acknowledged_by": ack.actor if acked else None,
                    "acknowledged_at": _iso(ack.acknowledged_at) if acked else None})
    return out


@router.get("/system-alerts")
def list_incidents(actor: Annotated[StaffActor, Depends(require_staff_role(R.SA, R.PA, R.AU))],
                   db: DbSession) -> dict[str, Any]:
    """Project-head decision 19 Nov 2026 (guard-list item 3): staff only, SA and PA; reads also AU. The path was
    `/system-incidents` (renamed so the Phase 2.8C incident guard stays as approved; CR-T93 for Session B)."""
    return {"items": incidents(db)}


class AckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None


@router.post("/system-alerts/{alert_id}/acknowledge")
def acknowledge(alert_id: str, body: AckBody, actor: Annotated[StaffActor, Depends(require_staff_role(R.SA, R.PA))],
                db: DbSession, now: Now) -> dict[str, Any]:
    incident_id = alert_id  # the ids and the response shape are unchanged (`sched-<task>`, `incident_id`)
    current = {i["incident_id"]: i for i in incidents(db)}.get(incident_id)
    if current is None:
        raise _fail(ErrorCode.NOT_FOUND, "No open incident with this id.", "incident_not_found")
    if current["acknowledged"]:
        raise _fail(ErrorCode.CONFLICT, "Already acknowledged.", "already_acknowledged")
    db.add(SystemIncidentAck(incident_id=incident_id, failures_at_ack=current["consecutive_failures"],
                             actor=actor.subject, reason_code=body.reason_code, note=body.note, acknowledged_at=now))
    db.flush()
    audit(db, kind="incident.acknowledged", actor=actor.subject, subject=incident_id, now=now, roles=_roles(actor),
          department="D12", reason_code=body.reason_code, after={"note": body.note})
    return {i["incident_id"]: i for i in incidents(db)}[incident_id]


# --- CR-B-F1-12 flags -------------------------------------------------------------------------------------------------


@router.get("/flags")
def flags(request: Request, actor: Annotated[StaffActor, Depends(require_staff_role(R.PA, R.SA, R.AU))]
          ) -> dict[str, Any]:
    settings = request.app.state.settings
    items = [{"key": name, "value": value} for name, value in sorted(settings.model_dump().items())
             if isinstance(value, bool) and (name.endswith("_enabled") or name.endswith("_enforced"))]
    return {"items": items, "app_env": str(settings.app_env), "payment_provider": str(settings.payment_provider),
            "editable": False}


# --- CR-B-F1-7 partner availability -----------------------------------------------------------------------------------

AvailabilityActor = Annotated[StaffActor, Depends(require_staff_role(R.PM, R.IO, R.DH))]


def _worker(db: Session, actor: StaffActor, worker_id: str) -> Worker:
    _scope(actor, {R.PM, R.IO}, (Department.D2, Department.D4))
    worker = db.get(Worker, worker_id)
    if worker is None:
        raise _fail(ErrorCode.NOT_FOUND, "Partner not found.", "partner_not_found")
    return worker


def _open_jobs(db: Session, worker_id: str, start: datetime, end: datetime, buffer: timedelta) -> list[Job]:
    return list(db.scalars(select(Job).where(
        Job.assigned_worker_id == worker_id, Job.status.not_in([s.value for s in TERMINAL_STATUSES]),
        Job.scheduled_at >= start - buffer, Job.scheduled_at < end + buffer).order_by(Job.scheduled_at)))


@router.get("/partners/{worker_id}/availability")
def availability(worker_id: str, actor: AvailabilityActor, db: DbSession, now: Now) -> dict[str, Any]:
    worker = _worker(db, actor, worker_id)
    today = _aware(now).astimezone(IST).date()
    return {"worker_id": worker.id, "active": worker.active,
            "weekly": [{"day_of_week": e.day_of_week, "start": e.start_time.strftime("%H:%M"),
                        "end": e.end_time.strftime("%H:%M")} for e in schedule_for(db, worker.id, active_only=True)],
            "exceptions": [{"date": x.exception_date.isoformat(), "type": x.exception_type, "reason": x.reason}
                           for x in exceptions_for(db, worker.id, today, today + MAX_WINDOW)]}


def _window(start: datetime, end: datetime) -> None:
    if end <= start:
        raise _fail(ErrorCode.VALIDATION, "`to` must be after `from`.", "window_invalid")
    if end - start > MAX_WINDOW:
        raise _fail(ErrorCode.VALIDATION, "A window may span at most 30 days.", "window_too_long")


@router.get("/partners/{worker_id}/availability/impact")
def impact(worker_id: str, request: Request, actor: AvailabilityActor, db: DbSession,
           from_: Annotated[AwareDatetime, Query(alias="from")], to: Annotated[AwareDatetime, Query()]
           ) -> dict[str, Any]:
    worker = _worker(db, actor, worker_id)
    _window(from_, to)
    buffer = timedelta(minutes=request.app.state.settings.instant_schedule_conflict_buffer_minutes)
    jobs = _open_jobs(db, worker.id, from_, to, buffer)
    return {"worker_id": worker.id, "buffer_minutes": int(buffer.total_seconds() // 60),
            "jobs": [{"job_id": j.id, "status": j.status, "scheduled_at": _iso(j.scheduled_at)} for j in jobs]}


class ExceptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: AwareDatetime = Field(alias="from")
    to: AwareDatetime
    reason_code: Code
    note: Note | None = None


@router.post("/partners/{worker_id}/availability/exceptions", status_code=201)
def add_exception(worker_id: str, body: ExceptionBody, request: Request, actor: AvailabilityActor, db: DbSession,
                  now: Now) -> dict[str, Any]:
    with _refusals_roll_back(db):
        worker = _worker(db, actor, worker_id)
        _window(body.from_, body.to)
        buffer = timedelta(minutes=request.app.state.settings.instant_schedule_conflict_buffer_minutes)
        clashes = _open_jobs(db, worker.id, body.from_, body.to, buffer)
        if clashes:
            raise _fail(ErrorCode.CONFLICT, "The partner has open jobs in this window.", "schedule_conflict",
                        job_ids=[j.id for j in clashes])
        first = body.from_.astimezone(IST).date()
        last = (body.to - timedelta(microseconds=1)).astimezone(IST).date()
        reason = body.reason_code + (f": {body.note}" if body.note else "")
        days: list[date] = []
        day = first
        while day <= last:
            put_exception(db, worker, day, ScheduleExceptionType.DAY_OFF, reason, [], now)
            days.append(day)
            day += timedelta(days=1)
        audit(db, kind="partner.availability_exception", actor=actor.subject, subject=worker.id, now=now,
              roles=_roles(actor), reason_code=body.reason_code,
              after={"from": body.from_.isoformat(), "to": body.to.isoformat(), "days": len(days)})
    return {"worker_id": worker.id, "type": "day_off", "dates": [d.isoformat() for d in days]}


# --- CR-B-F1-1 customer account ---------------------------------------------------------------------------------------

AccountActor = Annotated[StaffActor, Depends(require_staff_role(R.CM, R.DH))]


def _customer(db: Session, actor: StaffActor, customer_id: str) -> Customer:
    _scope(actor, {R.CM}, (Department.D1,))
    customer = db.get(Customer, customer_id)
    if customer is None:
        raise _fail(ErrorCode.NOT_FOUND, "Customer not found.", "customer_not_found")
    return customer


def _account(db: Session, customer: Customer) -> dict[str, Any]:
    parts = customer.name.split()
    history = db.scalars(select(StaffAuditEvent).where(StaffAuditEvent.subject == customer.id,
                                                       StaffAuditEvent.kind.like("customer.%"))
                         .order_by(StaffAuditEvent.id.desc()).limit(20))
    return {"customer_id": customer.id,
            "name_masked": (parts[0] if parts else "Customer") + (f" {parts[-1][0]}." if len(parts) > 1 else ""),
            "phone_masked": phone_masked(customer.phone_e164) if customer.phone_e164 else None,
            "state": "active" if customer.active else "blocked", "account_hold_active": "unknown",
            "history": [{"kind": h.kind, "actor": h.actor, "reason_code": h.reason_code,
                         "at": _iso(h.created_at)} for h in history]}


class ReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None


class CorrectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    email: str | None = None
    reason_code: Code
    note: Note | None = None


@router.get("/customers/{customer_id}/account")
def account(customer_id: str, actor: AccountActor, db: DbSession) -> dict[str, Any]:
    return _account(db, _customer(db, actor, customer_id))


def _set_active(db: Session, actor: StaffActor, customer_id: str, body: ReasonBody, now: datetime,
                active: bool) -> dict[str, Any]:
    with _refusals_roll_back(db):
        customer = _customer(db, actor, customer_id)
        if customer.active == active:
            raise _fail(ErrorCode.CONFLICT, "Nothing to change.", "not_blocked" if active else "already_blocked")
        customer.active = active
        db.flush()
        audit(db, kind="customer.restored" if active else "customer.blocked", actor=actor.subject, subject=customer.id,
              now=now, roles=_roles(actor), department="D1", reason_code=body.reason_code, after={"note": body.note})
    return _account(db, customer)


@router.post("/customers/{customer_id}/block")
def block(customer_id: str, body: ReasonBody, actor: AccountActor, db: DbSession, now: Now) -> dict[str, Any]:
    return _set_active(db, actor, customer_id, body, now, active=False)


@router.post("/customers/{customer_id}/restore")
def restore(customer_id: str, body: ReasonBody, actor: AccountActor, db: DbSession, now: Now) -> dict[str, Any]:
    return _set_active(db, actor, customer_id, body, now, active=True)


@router.post("/customers/{customer_id}/correct")
def correct(customer_id: str, body: CorrectBody, actor: AccountActor, db: DbSession, now: Now) -> dict[str, Any]:
    if body.email is not None:
        raise _fail(ErrorCode.VALIDATION, "Email is not stored in 05 (Firebase account).", "email_not_in_05")
    with _refusals_roll_back(db):
        customer = _customer(db, actor, customer_id)
        if body.name is None or body.name == customer.name:
            raise _fail(ErrorCode.VALIDATION, "Nothing to correct.", "nothing_to_correct")
        customer.name = body.name
        db.flush()
        audit(db, kind="customer.corrected", actor=actor.subject, subject=customer.id, now=now, roles=_roles(actor),
              department="D1", reason_code=body.reason_code, after={"fields": ["name"], "note": body.note})
    return _account(db, customer)
