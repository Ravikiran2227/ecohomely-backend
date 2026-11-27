"""C1 section 3 T item 3, parity batch A (OLD_ADMIN_PARITY section 5): masked record reads and partner suspension.
Staff realm only. Never a full phone number, address or e-mail; names masked "Ravi K.".

    GET  /operations/customers?state=active|blocked&q=&limit=&offset=          PM-06/07  CM, CS, DH(D1/D9), SA, AU
    GET  /operations/customers/{id}/360                                          PM-06     same
    GET  /operations/partners?active=&service_category=&q=&limit=&offset=      PM-10     PM, VO, IO, DH(D2/D4/D11), SA, AU
    GET  /operations/partners/{worker_id}/360                                    PM-10     same
    POST /operations/partners/{worker_id}/suspend    {reason_code, note?}        PM-11     PM, DH(D2)
    POST /operations/partners/{worker_id}/reactivate {reason_code, note?}        PM-11     DH(D2), SA; never the suspender
    GET  /operations/regular/bookings?status=&exceptions=&profession=&limit=&offset=  PM-15  BO, CS, DH(D3/D9), SA, AU
    GET  /operations/regular/bookings/{booking_id}                               PM-15     same (with the timeline)
    GET  /operations/search?q=                                                   PM-27     any staff; sections by scope

`q` matches an id exactly, a name prefix (3+ letters), or a FULL 10-digit phone number (a lookup, audited without the
number); a partial number never matches (no browsing)."""

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.jobs.enums import TERMINAL_STATUSES
from app.jobs.models import Job
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.teams.service import phone_masked
from app.workers.dependencies import DbSession
from app.workers.models import Worker
from app.workspace.catalog import aware
from app.workspace.router import heads, _no_contact

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Q = Annotated[str | None, Query(min_length=1, max_length=64)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
TEN_DIGITS = re.compile(r"^\+?(91)?(\d{10})$")
OPEN_REGULAR = ("pending",)  # not yet accepted by a partner (read model status)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else aware(value).isoformat()


def _fail(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _roles(actor: StaffActor) -> tuple[str, ...]:
    return tuple(sorted(r.value for r in actor.roles))


def name_masked(name: str | None) -> str | None:
    parts = (name or "").split()
    return (parts[0] + (f" {parts[-1][0]}." if len(parts) > 1 else "")) if parts else None


def _may(actor: StaffActor, roles: set[R], departments: tuple[str, ...]) -> bool:
    return bool(actor.roles & (roles | {R.SA, R.AU})) or any(heads(actor, d) for d in departments)


def _need(actor: StaffActor, roles: set[R], departments: tuple[str, ...]) -> None:
    if not _may(actor, roles, departments):
        raise _fail(ErrorCode.FORBIDDEN, "You may see only your own department's records.", "department_scope")


CUSTOMER_READ = ({R.CM, R.CS}, ("D1", "D9"))
PARTNER_READ = ({R.PM, R.VO, R.IO}, ("D2", "D4", "D11"))
REGULAR_READ = ({R.BO, R.CS}, ("D3", "D9"))
JOB_READ = ({R.IO, R.OC, R.CS, R.BO, R.FO, R.FA, R.QR}, ("D3", "D4", "D7", "D9", "D10"))
TICKET_READ = ({R.CS, R.CM, R.PM, R.IO}, ("D9",))


def _phone(q: str) -> str | None:
    m = TEN_DIGITS.match(q.replace(" ", "").replace("-", ""))
    return m.group(2) if m else None


def _lookup_audit(db: Session, actor: StaffActor, kind: str, matches: int, now: datetime) -> None:
    audit(db, kind=f"{kind}.phone_lookup", actor=actor.subject, subject=f"{kind}:lookup", now=now, roles=_roles(actor),
          after={"matches": matches})  # never the number


# --- customers (PM-06, PM-07) ---------------------------------------------------------------------------------------


def _customer_query(q: str | None, state: str | None) -> tuple[Any, bool]:
    query = select(Customer)
    if state is not None:
        query = query.where(Customer.active.is_(state == "active"))
    by_phone = False
    if q:
        phone = _phone(q)
        if phone:
            query, by_phone = query.where(Customer.phone_e164.endswith(phone)), True
        elif len(q) >= 3 and not q.isdigit():
            query = query.where(or_(Customer.id == q, func.lower(Customer.name).startswith(q.lower(), autoescape=True)))
        else:
            query = query.where(Customer.id == q)
    return query, by_phone


def _customer_row(c: Customer, jobs: dict[str, int]) -> dict[str, Any]:
    return {"customer_id": c.id, "name_masked": name_masked(c.name),
            "phone_masked": phone_masked(c.phone_e164) if c.phone_e164 else None,
            "state": "active" if c.active else "blocked", "instant_jobs": jobs.get(c.id, 0)}


@router.get("/customers")
def customers(actor: AnyStaff, db: DbSession, now: Now, q: Q = None,
              state: Literal["active", "blocked"] | None = None, limit: Limit = 50, offset: Offset = 0) -> dict[str, Any]:
    _need(actor, *CUSTOMER_READ)
    query, by_phone = _customer_query(q, state)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = list(db.scalars(query.order_by(Customer.id).limit(limit).offset(offset)))
    jobs = dict(db.execute(select(Job.customer_id, func.count()).where(Job.customer_id.in_([c.id for c in page]))
                           .group_by(Job.customer_id)).all()) if page else {}
    if by_phone:
        _lookup_audit(db, actor, "customer", total, now)
    return {"items": [_customer_row(c, jobs) for c in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total,
            "flagged_note": "Flagged accounts live in the Regular data (Firestore); 05 holds active / blocked only"}


@router.get("/customers/{customer_id}/360")
def customer_360(customer_id: Annotated[str, PathParam(max_length=64)], request: Request, actor: AnyStaff,
                 db: DbSession, now: Now) -> dict[str, Any]:
    from app.payments.models import Payment
    from app.ratings.models import JobRating
    from app.regular_rm.models import RegularRmBooking
    from app.support.models import SupportTicket
    from app.tolet.models import ToletListingState

    _need(actor, *CUSTOMER_READ)
    c = db.get(Customer, customer_id)
    if c is None:
        raise _fail(ErrorCode.NOT_FOUND, "Customer not found.", "customer_not_found")
    jobs = list(db.scalars(select(Job).where(Job.customer_id == c.id).order_by(Job.created_at.desc())))
    job_ids = [j.id for j in jobs]
    pay = db.execute(select(func.count(), func.coalesce(func.sum(Payment.amount_minor), 0),
                            func.coalesce(func.sum(Payment.refunded_minor), 0)).where(
        Payment.job_id.in_(job_ids), Payment.status == "captured")).one() if job_ids else (0, 0, 0)
    tickets = list(db.scalars(select(SupportTicket).where(SupportTicket.owner_type == "customer",
                                                          SupportTicket.owner_id == c.id)
                              .order_by(SupportTicket.created_at.desc()).limit(10)))
    about = db.execute(select(func.count(), func.avg(JobRating.stars)).where(
        JobRating.party == "partner", JobRating.ratee_id == c.id)).one()
    uid = c.auth_subject
    regular: dict[str, Any] = {"source": "read_model", "enabled": bool(request.app.state.settings.regular_read_model_enabled)}
    if uid:
        rows = list(db.scalars(select(RegularRmBooking).where(RegularRmBooking.customer_uid == uid)
                               .order_by(RegularRmBooking.occurred_at.desc()).limit(20)))
        regular.update({"total": db.scalar(select(func.count()).select_from(RegularRmBooking).where(
            RegularRmBooking.customer_uid == uid)) or 0, "recent": [_rm_row(b, now) for b in rows]})
        tolet = [{"listing_id": t.listing_id, "active_until": _iso(t.active_until),
                  "moderation_state": t.moderation_state}
                 for t in db.scalars(select(ToletListingState).where(ToletListingState.owner_uid == uid))]
    else:
        regular.update({"total": 0, "recent": []})
        tolet = []
    return {"customer": _customer_row(c, {c.id: len(jobs)}),
            "instant": {"jobs_total": len(jobs),
                        "jobs_open": sum(1 for j in jobs if j.status not in {s.value for s in TERMINAL_STATUSES}),
                        "recent": [{"job_id": j.id, "status": j.status, "service_category": j.service_category,
                                    "booking_timing": j.booking_timing or "asap", "scheduled_at": _iso(j.scheduled_at),
                                    "total_minor": j.total_minor} for j in jobs[:20]],
                        "payments": {"captured": int(pay[0]), "captured_minor": int(pay[1]),
                                     "refunded_minor": int(pay[2]), "currency": "INR"}},
            "regular": regular,
            "tickets": {"open": sum(1 for t in tickets if t.status != "closed"),
                        "recent": [{"ticket_id": t.id, "category": t.category, "status": t.status,
                                    "subject": t.subject, "created_at": _iso(t.created_at)} for t in tickets]},
            "tolet": tolet,
            "ratings_about_customer": {"count": int(about[0]), "average": round(float(about[1]), 2) if about[1] else None},
            "audit": {"record_type": "customer", "record_id": c.id}}


# --- partners (PM-10, PM-11) ----------------------------------------------------------------------------------------


def _partner_row(w: Worker) -> dict[str, Any]:
    return {"worker_id": w.id, "name_masked": name_masked(w.name), "phone_masked": phone_masked(w.phone),
            "service_category": w.service_category, "workforce_type": w.workforce_type, "active": w.active}


@router.get("/partners")
def partners(actor: AnyStaff, db: DbSession, now: Now, q: Q = None, active: bool | None = None,
             service_category: Annotated[str | None, Query(max_length=100)] = None, limit: Limit = 50,
             offset: Offset = 0) -> dict[str, Any]:
    _need(actor, *PARTNER_READ)
    query = select(Worker)
    if active is not None:
        query = query.where(Worker.active.is_(active))
    if service_category:
        query = query.where(Worker.service_category == service_category)
    by_phone = False
    if q:
        phone = _phone(q)
        if phone:
            query, by_phone = query.where(Worker.phone.endswith(phone)), True
        elif len(q) >= 3 and not q.isdigit():
            query = query.where(or_(Worker.id == q, func.lower(Worker.name).startswith(q.lower(), autoescape=True)))
        else:
            query = query.where(Worker.id == q)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = list(db.scalars(query.order_by(Worker.id).limit(limit).offset(offset)))
    if by_phone:
        _lookup_audit(db, actor, "partner", total, now)
    return {"items": [_partner_row(w) for w in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


def _worker(db: Session, worker_id: str) -> Worker:
    w = db.get(Worker, worker_id)
    if w is None:
        raise _fail(ErrorCode.NOT_FOUND, "Partner not found.", "partner_not_found")
    return w


@router.get("/partners/{worker_id}/360")
def partner_360(worker_id: Annotated[str, PathParam(max_length=64)], request: Request, actor: AnyStaff,
                db: DbSession, now: Now) -> dict[str, Any]:
    from app.activation.service import events
    from app.earnings.models import EarningEntry
    from app.gates import service as gates
    from app.onboarding.models import WorkerApplication, WorkerKycDocument
    from app.ratings.models import JobRating
    from app.ratings.moderation_models import ReviewModeration
    from app.teams.models import WorkerTeamMember

    _need(actor, *PARTNER_READ)
    w = _worker(db, worker_id)
    subject = w.auth_subject or ""
    application = db.scalar(select(WorkerApplication).where(WorkerApplication.worker_id == w.id)
                            .order_by(WorkerApplication.created_at.desc()).limit(1))
    docs = list(db.scalars(select(WorkerKycDocument).where(
        WorkerKycDocument.application_id == application.id))) if application else []
    gate_rows = [{"gate": g.gate, "name": g.name, "state": g.state, "decided_at": _iso(g.decided_at),
                  "reason_code": g.reason_code}
                 for g in gates.gate_states(db, subject, now,
                                            required_documents=request.app.state.settings.kyc_required_documents)
                 ] if subject else []
    sub = gates.effective_subscription(db, subject) if subject else None
    member = db.scalar(select(WorkerTeamMember).where(WorkerTeamMember.auth_subject == subject,
                                                      WorkerTeamMember.status == "active")) if subject else None
    hidden = select(ReviewModeration.rating_id).where(ReviewModeration.state == "hidden")
    rating = db.execute(select(func.count(), func.avg(JobRating.stars)).where(
        JobRating.party == "customer", JobRating.ratee_id == w.id, JobRating.id.not_in(hidden))).one()
    earned = dict(db.execute(select(EarningEntry.fee_status, func.sum(EarningEntry.fee_minor)).where(
        EarningEntry.worker_id == w.id).group_by(EarningEntry.fee_status)).all())
    weeks = db.execute(select(EarningEntry.week, func.sum(EarningEntry.fee_minor)).where(
        EarningEntry.worker_id == w.id).group_by(EarningEntry.week).order_by(EarningEntry.week.desc()).limit(4)).all()
    jobs = dict(db.execute(select(Job.status, func.count()).where(Job.assigned_worker_id == w.id)
                           .group_by(Job.status)).all())
    terminal = {s.value for s in TERMINAL_STATUSES}
    return {"partner": {**_partner_row(w), "application_status": application.status if application else None,
                        "partner_type": application.partner_type if application else None},
            "gates": gate_rows,
            "documents": [{"doc_type": d.doc_type, "status": d.status, "verified_at": _iso(d.verified_at)} for d in docs],
            "subscription": {"state": gates.subscription_state(sub, now)},
            "team": {"team_id": member.team_id, "role": member.role} if member else None,
            "service_pincodes": gates.approved_pincodes_of(db, w.id),
            "ratings": {"instant": {"count": int(rating[0]),
                                    "average": round(float(rating[1]), 2) if rating[1] else None},
                        "regular": {"source": "not_in_05"}},
            "jobs": {"open": sum(n for s, n in jobs.items() if s not in terminal),
                     "completed": int(jobs.get("completed", 0))},
            "earnings": {"by_status_minor": {k: int(v or 0) for k, v in earned.items()},
                         "recent_weeks": [{"week": wk, "fee_minor": int(v or 0)} for wk, v in weeks], "currency": "INR",
                         "detail": "D7 payouts"},
            "status_history": [{"event_type": e.event_type, "reason": e.reason, "actor_id": e.actor_id,
                                "at": _iso(e.created_at)} for e in events(db, w.id)[-10:]],
            "audit": {"record_type": "partner", "record_id": w.id}}


class StatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: Code
    note: Note | None = None

    @model_validator(mode="after")
    def _other_needs_note(self) -> "StatusBody":
        if self.reason_code == "other" and not self.note:
            raise ValueError("note is required when reason_code is other")
        return self


@router.post("/partners/{worker_id}/suspend")
def suspend(worker_id: Annotated[str, PathParam(max_length=64)], body: StatusBody, actor: AnyStaff, db: DbSession,
            now: Now) -> dict[str, Any]:
    from app.activation import service

    with _refusals_roll_back(db):
        if not (R.PM in actor.roles or heads(actor, "D2")):
            raise _fail(ErrorCode.FORBIDDEN, "Partner Management suspends partners.", "department_scope")
        _no_contact(body.note, "note")
        w = service.load_worker(db, worker_id, lock=True)
        if not w.active:
            raise _fail(ErrorCode.CONFLICT, "This partner is not active.", "already_inactive")
        reason = body.reason_code + (f": {body.note}" if body.note else "")
        service.set_active(db, worker_id, False, actor_id=actor.subject, reason=reason, now=now)
        audit(db, kind="partner.suspended", actor=actor.subject, subject=worker_id, now=now, roles=_roles(actor),
              department="D2", reason_code=body.reason_code, before={"active": True},
              after={"active": False, "note": body.note})
        return {"worker_id": worker_id, "active": False, "changed": True}


@router.post("/partners/{worker_id}/reactivate")
def reactivate(worker_id: Annotated[str, PathParam(max_length=64)], body: StatusBody, actor: AnyStaff, db: DbSession,
               now: Now) -> dict[str, Any]:
    from app.activation import service

    with _refusals_roll_back(db):
        if not (heads(actor, "D2") or R.SA in actor.roles):
            raise _fail(ErrorCode.FORBIDDEN, "The head of Partner Management or SA re-activates.", "department_scope")
        _no_contact(body.note, "note")
        w = service.load_worker(db, worker_id, lock=True)
        if w.active:
            raise _fail(ErrorCode.CONFLICT, "This partner is active.", "already_active")
        history = service.events(db, worker_id)
        if not any(e.event_type == "activated" for e in history):
            raise _fail(ErrorCode.CONFLICT, "First activation goes through gate 6.", "never_activated")
        last_off = next((e for e in reversed(history) if e.event_type == "deactivated"), None)
        if last_off is not None and last_off.actor_id == actor.subject:
            raise _fail(ErrorCode.FORBIDDEN, "The person who suspended may not re-activate.", "two_person_rule")
        service.set_active(db, worker_id, True, actor_id=actor.subject, reason=body.reason_code, now=now)
        audit(db, kind="partner.reactivated", actor=actor.subject, subject=worker_id, now=now, roles=_roles(actor),
              department="D2", reason_code=body.reason_code, before={"active": False},
              after={"active": True, "note": body.note})
        return {"worker_id": worker_id, "active": True, "changed": True}


# --- Regular board (PM-15) ------------------------------------------------------------------------------------------


def _exception(b: Any, now: datetime) -> str | None:
    start = b.scheduled_at
    if b.status in OPEN_REGULAR and start is not None and aware(start) < aware(now):
        return "not_accepted_before_start"
    if b.additional_work_status in ("requested", "pending"):
        return "extra_work_unanswered"
    if b.status == "completed" and b.payment_status != "paid":
        return "completed_unpaid"
    return None


def _rm_row(b: Any, now: datetime) -> dict[str, Any]:
    return {"booking_id": b.booking_id, "status": b.status, "job_stage": b.job_stage, "profession": b.profession,
            "city": b.city, "scheduled_at": _iso(b.scheduled_at), "time_slot_hour": b.time_slot_hour,
            "booked_at": _iso(b.booked_at), "total_minor": b.total_minor, "payment_status": b.payment_status,
            "additional_work_status": b.additional_work_status, "partner_assigned": bool(b.partner_uid),
            "customer_uid": b.customer_uid, "partner_uid": b.partner_uid, "last_action": b.last_action,
            "updated_at": _iso(b.occurred_at), "exception": _exception(b, now)}


def _rm_on(request: Request) -> None:
    if not request.app.state.settings.regular_read_model_enabled:
        raise _fail(ErrorCode.NOT_FOUND, "The Regular read model is off.", "read_model_off")


@router.get("/regular/bookings")
def regular_bookings(request: Request, actor: AnyStaff, db: DbSession, now: Now,
                     status: Annotated[str | None, Query(max_length=32)] = None, exceptions: bool = False,
                     profession: Annotated[str | None, Query(max_length=100)] = None, limit: Limit = 50,
                     offset: Offset = 0) -> dict[str, Any]:
    from app.regular_rm.models import RegularRmBooking as B

    _need(actor, *REGULAR_READ)
    _rm_on(request)
    query = select(B)
    if status:
        query = query.where(B.status == status)
    if profession:
        query = query.where(B.profession == profession)
    if exceptions:  # the three exception rules, in SQL terms
        query = query.where(or_(B.status.in_(OPEN_REGULAR) & (B.scheduled_at < now),
                                B.additional_work_status.in_(("requested", "pending")),
                                (B.status == "completed") & (B.payment_status != "paid")))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = list(db.scalars(query.order_by(B.scheduled_at.is_(None), B.scheduled_at, B.booking_id)
                           .limit(limit).offset(offset)))
    return {"items": [_rm_row(b, now) for b in page], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total, "source": "read_model"}


@router.get("/regular/bookings/{booking_id}")
def regular_booking(booking_id: Annotated[str, PathParam(max_length=100)], request: Request, actor: AnyStaff,
                    db: DbSession, now: Now) -> dict[str, Any]:
    from app.regular_rm.models import RegularRmBooking, RegularRmEvent

    _need(actor, *REGULAR_READ)
    _rm_on(request)
    b = db.get(RegularRmBooking, booking_id)
    if b is None:
        raise _fail(ErrorCode.NOT_FOUND, "No such Regular booking in the read model.", "booking_unknown")
    timeline = db.scalars(select(RegularRmEvent).where(RegularRmEvent.booking_id == booking_id)
                          .order_by(RegularRmEvent.seq))
    return {**_rm_row(b, now), "amount_minor": b.amount_minor, "additional_work_minor": b.additional_work_minor,
            "payment_source": b.payment_source, "cancelled_by": b.cancelled_by,
            "cancellation_reason_code": b.cancellation_reason_code, "invoice_linked": b.invoice_linked,
            "completed_with_otp": b.completed_with_otp,
            "timeline": [{"seq": e.seq, "action": e.action, "status": e.status, "occurred_at": _iso(e.occurred_at)}
                         for e in timeline],
            "actions": "Regular actions run in the Functions (T2, PM-16); this is a read"}


# --- search (PM-27) -------------------------------------------------------------------------------------------------


@router.get("/search")
def search(request: Request, actor: AnyStaff, db: DbSession, now: Now,
           q: Annotated[str, Query(min_length=2, max_length=64)]) -> dict[str, Any]:
    from app.regular_rm.models import RegularRmBooking
    from app.support.models import SupportTicket

    q = q.strip()
    out: dict[str, Any] = {"q_kind": "phone" if _phone(q) else "text", "sections": {}}
    prefix = len(q) >= 4 and not _phone(q)
    if _may(actor, *JOB_READ) and not _phone(q):
        jobs = db.scalars(select(Job).where(Job.id.startswith(q, autoescape=True) if prefix else Job.id == q).limit(10))
        out["sections"]["jobs"] = [{"job_id": j.id, "status": j.status, "service_category": j.service_category}
                                   for j in jobs]
    if _may(actor, *CUSTOMER_READ):
        query, by_phone = _customer_query(q, None)
        rows = list(db.scalars(query.order_by(Customer.id).limit(10)))
        if by_phone:
            _lookup_audit(db, actor, "customer", len(rows), now)
        out["sections"]["customers"] = [_customer_row(c, {}) for c in rows]
    if _may(actor, *PARTNER_READ):
        found = partners(actor, db, now, q=q, limit=10)  # the same matching rules (and audit) as the list
        out["sections"]["partners"] = found["items"]
    if _may(actor, *TICKET_READ) and not _phone(q):
        tickets = db.scalars(select(SupportTicket).where(
            SupportTicket.id.startswith(q, autoescape=True) if prefix else SupportTicket.id == q).limit(10))
        out["sections"]["tickets"] = [{"ticket_id": t.id, "status": t.status, "category": t.category} for t in tickets]
    if _may(actor, *REGULAR_READ) and request.app.state.settings.regular_read_model_enabled and not _phone(q):
        rows = db.scalars(select(RegularRmBooking).where(
            RegularRmBooking.booking_id.startswith(q, autoescape=True) if prefix else RegularRmBooking.booking_id == q).limit(10))
        out["sections"]["regular_bookings"] = [{"booking_id": b.booking_id, "status": b.status,
                                                "profession": b.profession} for b in rows]
    return out
