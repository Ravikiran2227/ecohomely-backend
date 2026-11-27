"""T-I (contract E-122 to E-125): support tickets, "My work" and the command centre.

    POST /customer/tickets, GET /customer/tickets, GET /customer/tickets/{id}, POST /customer/tickets/{id}/messages   E-124
    the same under /worker/tickets (the assigned partner / the partner themselves)                                   E-124
    GET/POST /operations/tickets, GET /operations/tickets/{id}, POST .../messages, .../assign, .../status            E-125
         view: CS, DH, CM, PM, IO, AU; act: CS, DH of D9; create on behalf of a customer: CS, DH of D9
    GET  /operations/my-work                                                                                         E-122
    GET  /operations/command-center                                                                                  E-123

Categories: booking, payment, refund, safety, partner_conduct, customer_conduct, account, mpin_reset, other (422
`category_invalid`); 409 `ticket_closed`; Idempotency-Key on create."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from app.audit.service import record as audit
from app.auth.dependencies import CurrentWorker
from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.identity import CurrentCustomer
from app.customers.models import Customer
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.jobs.models import Job
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.support import service
from app.support.models import SupportTicket, TicketCategory, TicketStatus
from app.workers.dependencies import CurrentWorkerRecord, DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

customer_router = APIRouter(prefix="/customer/tickets", tags=["support"])
worker_router = APIRouter(prefix="/worker/tickets", tags=["support"])
staff_router = APIRouter(prefix="/operations", tags=["operations"])


def _iso(value: datetime | None) -> str | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _sla(request: Request) -> service.Sla:
    s = request.app.state.settings
    return service.Sla(first_response_business_hours=s.support_first_response_business_hours,
                       resolution_hours=s.support_resolution_hours, safety_minutes=s.support_safety_minutes,
                       business_start_hour=s.support_business_start_hour, business_end_hour=s.support_business_end_hour,
                       business_days=s.support_business_days)


def view(t: SupportTicket, now: datetime, *, with_messages: list[Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": t.id, "status": t.status, "category": t.category, "subject": t.subject, "job_id": t.job_id,
        "sla_due_at": _iso(service.sla_due_at(t)), "sla_state": service.sla_state(t, now),
        "created_at": _iso(t.created_at), "updated_at": _iso(t.updated_at), "first_response_at": _iso(t.first_response_at),
        "resolved_at": _iso(t.resolved_at)}
    if with_messages is not None:
        out["description"] = t.description
        out["messages"] = [{"id": m.id, "author_type": m.author_type, "body": m.body, "created_at": _iso(m.created_at)}
                           for m in with_messages]
    return out


def staff_view(t: SupportTicket, now: datetime, messages: list[Any] | None = None) -> dict[str, Any]:
    return {**view(t, now, with_messages=messages), "owner_type": t.owner_type, "owner_id": t.owner_id,
            "assignee_id": t.assignee_id, "created_by": t.created_by}


class TicketBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    description: Body
    job_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None = None
    subject: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None


class MessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: Body


def _category(value: str) -> TicketCategory:
    try:
        return TicketCategory(value)
    except ValueError:
        raise ApiError(ErrorCode.VALIDATION, "This category is not valid.",
                       details={"reason": "category_invalid", "allowed": [c.value for c in TicketCategory]}) from None


def _create(db: Any, request: Request, response: Response, owner_type: str, owner_id: str, job_id: str | None,
            body: TicketBody, key: str, now: datetime) -> dict[str, Any]:
    category = _category(body.category)
    ticket, created = service.create(
        db, owner_type=owner_type, owner_id=owner_id, job_id=job_id, category=category,
        subject=body.subject or body.description[:120], description=body.description, created_by=owner_id, key=key,
        now=now, sla=_sla(request))
    response.status_code = 201 if created else 200
    return view(ticket, now)


def _own_ticket(db: Any, owner_type: str, owner_id: str, ticket_id: str) -> SupportTicket:
    ticket = service.load(db, ticket_id)
    if ticket.owner_type != owner_type or ticket.owner_id != owner_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Ticket not found.")  # another person's ticket looks like a missing one
    return ticket


@customer_router.post("", status_code=201)
def customer_create(body: TicketBody, key: IdempotencyKey, request: Request, response: Response,
                    customer: CurrentCustomer, db: DbSession, now: Now) -> dict[str, Any]:
    if body.job_id is not None:
        customers.owned_job(db, customer.id, body.job_id)  # 404 / 403 for a job that is not theirs
    return _create(db, request, response, "customer", customer.id, body.job_id, body, key, now)


@customer_router.get("")
def customer_list(customer: CurrentCustomer, db: DbSession, now: Now) -> dict[str, Any]:
    rows = db.scalars(select(SupportTicket).where(SupportTicket.owner_type == "customer",
                                                  SupportTicket.owner_id == customer.id)
                      .order_by(SupportTicket.created_at.desc()).limit(100))
    return {"items": [view(t, now) for t in rows]}


@customer_router.get("/{ticket_id}")
def customer_get(ticket_id: str, customer: CurrentCustomer, db: DbSession, now: Now) -> dict[str, Any]:
    t = _own_ticket(db, "customer", customer.id, ticket_id)
    return view(t, now, with_messages=service.messages(db, t.id))


@customer_router.post("/{ticket_id}/messages", status_code=201)
def customer_message(ticket_id: str, body: MessageBody, customer: CurrentCustomer, db: DbSession,
                     now: Now) -> dict[str, Any]:
    t = _own_ticket(db, "customer", customer.id, ticket_id)
    service.add_message(db, t, "customer", customer.id, body.body, now)
    return view(t, now, with_messages=service.messages(db, t.id))


@worker_router.post("", status_code=201)
def worker_create(body: TicketBody, key: IdempotencyKey, request: Request, response: Response, identity: CurrentWorker,
                  _: CurrentWorkerRecord, db: DbSession, now: Now) -> dict[str, Any]:
    if body.job_id is not None:
        from app.jobs.transitions import load_owned_job

        load_owned_job(db, body.job_id, identity)  # their own job only
    return _create(db, request, response, "partner", identity.worker_id, body.job_id, body, key, now)


@worker_router.get("")
def worker_list(identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession, now: Now) -> dict[str, Any]:
    rows = db.scalars(select(SupportTicket).where(SupportTicket.owner_type == "partner",
                                                  SupportTicket.owner_id == identity.worker_id)
                      .order_by(SupportTicket.created_at.desc()).limit(100))
    return {"items": [view(t, now) for t in rows]}


@worker_router.get("/{ticket_id}")
def worker_get(ticket_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
               now: Now) -> dict[str, Any]:
    t = _own_ticket(db, "partner", identity.worker_id, ticket_id)
    return view(t, now, with_messages=service.messages(db, t.id))


@worker_router.post("/{ticket_id}/messages", status_code=201)
def worker_message(ticket_id: str, body: MessageBody, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                   now: Now) -> dict[str, Any]:
    t = _own_ticket(db, "partner", identity.worker_id, ticket_id)
    service.add_message(db, t, "partner", identity.worker_id, body.body, now)
    return view(t, now, with_messages=service.messages(db, t.id))


# --- staff (E-125) ---------------------------------------------------------------------------------------------------

TicketViewer = Annotated[StaffActor, Depends(require_staff_role(R.CS, R.DH, R.CM, R.PM, R.IO, R.AU))]
TicketActor = Annotated[StaffActor, Depends(require_staff_role(R.CS, R.DH))]


def _may_act(actor: StaffActor) -> None:
    ensure_head_of(actor, Department.D9, unless=frozenset({R.CS}))  # a DH acts for Customer Support (D9) only


@staff_router.get("/tickets")
def staff_list(actor: TicketViewer, db: DbSession, now: Now, status: TicketStatus | None = None,
               category: TicketCategory | None = None, assignee_id: Annotated[str | None, Query(max_length=64)] = None,
               limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    query = select(SupportTicket)
    if status is not None:
        query = query.where(SupportTicket.status == status.value)
    if category is not None:
        query = query.where(SupportTicket.category == category.value)
    if assignee_id is not None:
        query = query.where(SupportTicket.assignee_id == assignee_id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(SupportTicket.created_at, SupportTicket.id).limit(limit).offset(offset))
    return {"items": [staff_view(t, now) for t in rows], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}


@staff_router.get("/tickets/{ticket_id}")
def staff_get(ticket_id: str, actor: TicketViewer, db: DbSession, now: Now) -> dict[str, Any]:
    t = service.load(db, ticket_id)
    return staff_view(t, now, service.messages(db, t.id))


class OnBehalfBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    category: str
    subject: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: Body | None = None
    job_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None = None


@staff_router.post("/tickets", status_code=201)
def staff_create(body: OnBehalfBody, key: IdempotencyKey, request: Request, response: Response, actor: TicketActor,
                 db: DbSession, now: Now) -> dict[str, Any]:
    """E-125 (CR-B6): a ticket on behalf of a customer; a `safety` ticket starts the 15-minute clock."""
    _may_act(actor)
    category = _category(body.category)
    if db.get(Customer, body.customer_id) is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Customer not found.")
    if body.job_id is not None:
        job = db.get(Job, body.job_id)
        if job is None or job.customer_id != body.customer_id:
            raise ApiError(ErrorCode.NOT_FOUND, "Job not found for this customer.")
    ticket, created = service.create(
        db, owner_type="customer", owner_id=body.customer_id, job_id=body.job_id, category=category,
        subject=body.subject, description=body.description or body.subject, created_by=actor.subject, key=key, now=now,
        sla=_sla(request))
    if created:
        audit(db, kind="ticket.created_for_customer", actor=actor.subject, subject=f"ticket:{ticket.id}", now=now,
              roles=actor.roles, department=Department.D9.value, reason_code=category.value)
    response.status_code = 201 if created else 200
    return staff_view(ticket, now)


@staff_router.post("/tickets/{ticket_id}/messages", status_code=201)
def staff_message(ticket_id: str, body: MessageBody, actor: TicketActor, db: DbSession, now: Now) -> dict[str, Any]:
    _may_act(actor)
    t = service.load(db, ticket_id, lock=True)
    service.add_message(db, t, "staff", actor.subject, body.body, now)
    audit(db, kind="ticket.replied", actor=actor.subject, subject=f"ticket:{t.id}", now=now, roles=actor.roles,
          department=Department.D9.value)
    return staff_view(t, now, service.messages(db, t.id))


class AssignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignee_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


@staff_router.post("/tickets/{ticket_id}/assign")
def staff_assign(ticket_id: str, body: AssignBody, actor: TicketActor, db: DbSession, now: Now) -> dict[str, Any]:
    from app.staff.models import StaffMember

    _may_act(actor)
    if db.get(StaffMember, body.assignee_id) is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Staff member not found.", details={"reason": "staff_unknown"})
    t = service.load(db, ticket_id, lock=True)
    if t.status == TicketStatus.CLOSED.value:
        raise ApiError(ErrorCode.CONFLICT, "This ticket is closed.", details={"reason": "ticket_closed"})
    before = t.assignee_id
    t.assignee_id, t.updated_at = body.assignee_id, now
    db.flush()
    audit(db, kind="ticket.assigned", actor=actor.subject, subject=f"ticket:{t.id}", now=now, roles=actor.roles,
          department=Department.D9.value, before={"assignee_id": before}, after={"assignee_id": body.assignee_id})
    return staff_view(t, now)


class StatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["open", "pending", "resolved", "closed"]
    reason_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None


@staff_router.post("/tickets/{ticket_id}/status")
def staff_status(ticket_id: str, body: StatusBody, actor: TicketActor, db: DbSession, now: Now) -> dict[str, Any]:
    """`resolved` and `closed` need a `reason_code` (422 `reason_required`)."""
    _may_act(actor)
    if body.status in ("resolved", "closed") and not body.reason_code:
        raise ApiError(ErrorCode.VALIDATION, "A reason code is required to resolve or close a ticket.",
                       details={"reason": "reason_required"})
    t = service.load(db, ticket_id, lock=True)
    before = t.status
    service.set_status(db, t, TicketStatus(body.status), now)
    audit(db, kind="ticket.status_changed", actor=actor.subject, subject=f"ticket:{t.id}", now=now, roles=actor.roles,
          department=Department.D9.value, reason_code=body.reason_code, before={"status": before},
          after={"status": t.status})
    return staff_view(t, now)
