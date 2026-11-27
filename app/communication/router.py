"""Department 14 In-house Communication & Chat (handover v1.32 10P item 3; NEW / RECONSTRUCTED, CR-T82..T84). Behind
COMMUNICATION_HUB_ENABLED.

    GET  /operations/conversations?status=&category=&assigned=      CO, DH(D14); SA, AU view
    GET  /operations/conversations/{ticket_id}                       as the list (support messages; never the chat)
    POST /operations/conversations/{ticket_id}/claim                 CO (compare-and-set on the ticket's assignee)
    POST /operations/conversations/{ticket_id}/assign                DH(D14) {assignee_id (a CS or CO), reason_code}
    POST /operations/conversations/{ticket_id}/chat-oversight        CO, DH(D14) {reason_code, note?, minutes?}
    POST /operations/chat-oversight/{grant_id}/end                   the holder or DH(D14)
    GET  /operations/chat-oversight?active=                          CO, DH(D14); SA, AU view
    POST /operations/conversations/{ticket_id}/moderation            CO, DH(D14) {decision: block|no_action, reason_code}
    POST /operations/chat-moderation/{decision_id}/lift              DH(D14), never the person who blocked
    GET  /internal/chat/status?job_id=&staff_id=                     service realm (Functions): blocked? oversight?

The support conversations are the existing support tickets (D9 answers them; the D14 inbox reads them, links the job
and assigns). Customer<->partner chat messages are never stored or read by 05. Every action is audited (D14)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, require_staff_role
from app.communication.models import REPORT_CATEGORIES, ChatModerationDecision, ChatOversightGrant
from app.consent.service_auth import InternalService
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.jobs.models import Job
from app.service_area.router import _refusals_roll_back
from app.staff.models import StaffRole as R
from app.staff.models import StaffRoleGrant
from app.support import service as support
from app.support.models import SupportTicket, TicketMessage
from app.workers.dependencies import DbSession
from app.workspace.router import heads

router = APIRouter(prefix="/operations", tags=["operations"])
internal_router = APIRouter(prefix="/internal/chat", tags=["internal"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
DEPARTMENT = "D14"
OPEN = ("open", "pending")
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                              pattern=r"^[a-z0-9_]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Id = Annotated[str, StringConstraints(min_length=1, max_length=64)]


def _refuse(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).astimezone(UTC).isoformat()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _worker(actor: StaffActor) -> bool:
    return R.CO in actor.roles or heads(actor, DEPARTMENT)


def _viewer(actor: StaffActor) -> bool:
    return _worker(actor) or bool(actor.roles & {R.SA, R.AU})


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise _refuse(ErrorCode.FORBIDDEN, message, "department_scope", department=DEPARTMENT)


def _log(db: Session, kind: str, actor: StaffActor | str, subject: str, now: datetime, **extra: Any) -> None:
    who = actor if isinstance(actor, str) else actor.subject
    roles = () if isinstance(actor, str) else tuple(sorted(r.value for r in actor.roles))
    audit(db, kind=kind, actor=who, subject=subject, now=now, roles=roles, department=DEPARTMENT, **extra)


def _ticket(db: Session, ticket_id: str) -> SupportTicket:
    row = db.get(SupportTicket, ticket_id)
    if row is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such conversation.", "conversation_not_found")
    return row


def _active_grant(g: ChatOversightGrant, ticket: SupportTicket | None, now: datetime) -> bool:
    return g.ended_at is None and _aware(g.expires_at) > now and ticket is not None and ticket.status in OPEN


def chat_blocked(db: Session, job_id: str) -> bool:
    return db.scalar(select(ChatModerationDecision.id).where(
        ChatModerationDecision.job_id == job_id, ChatModerationDecision.decision == "block",
        ChatModerationDecision.lifted_at.is_(None)).limit(1)) is not None


def _job_link(db: Session, job_id: str | None) -> dict[str, Any] | None:
    if job_id is None:
        return None
    job = db.get(Job, job_id)
    if job is None:
        return {"id": job_id}
    return {"id": job.id, "status": job.status, "package_name": job.package_name,
            "scheduled_at": _iso(job.scheduled_at), "chat_blocked": chat_blocked(db, job.id)}


def _conversation(db: Session, t: SupportTicket, now: datetime) -> dict[str, Any]:
    count, last = db.execute(select(func.count(TicketMessage.id), func.max(TicketMessage.created_at)).where(
        TicketMessage.ticket_id == t.id)).one()
    last_author = db.scalar(select(TicketMessage.author_type).where(TicketMessage.ticket_id == t.id)
                            .order_by(TicketMessage.id.desc()).limit(1))
    decision = db.scalar(select(ChatModerationDecision).where(ChatModerationDecision.ticket_id == t.id))
    return {"ticket_id": t.id, "channel": "support", "status": t.status, "category": t.category,
            "subject": t.subject, "owner_type": t.owner_type, "assignee_id": t.assignee_id,
            "sla_due_at": _iso(support.sla_due_at(t)), "sla_state": support.sla_state(t, now),
            "message_count": int(count or 0), "last_message_at": _iso(last), "last_author_type": last_author,
            "job": _job_link(db, t.job_id), "report": t.category in REPORT_CATEGORIES and t.job_id is not None,
            "moderation": None if decision is None else _decision_view(decision),
            "created_at": _iso(t.created_at), "updated_at": _iso(t.updated_at)}


# --- inbox -----------------------------------------------------------------------------------------------------------


@router.get("/conversations")
def inbox(actor: AnyStaff, db: DbSession, now: Now,
          status: Literal["open", "pending", "resolved", "closed", "active"] = "active",
          category: Annotated[str | None, Query(max_length=24)] = None,
          assigned: Literal["any", "unassigned", "mine"] = "any") -> dict[str, Any]:
    """The unified inbox of support conversations (tickets), newest activity first. `active` = open + pending."""
    _need(_viewer(actor), "Communication (CO), the head of D14, SA and AU see the inbox.")
    query = select(SupportTicket)
    query = query.where(SupportTicket.status.in_(OPEN) if status == "active" else SupportTicket.status == status)
    if category is not None:
        query = query.where(SupportTicket.category == category)
    if assigned == "unassigned":
        query = query.where(SupportTicket.assignee_id.is_(None))
    elif assigned == "mine":
        query = query.where(SupportTicket.assignee_id == actor.subject)
    rows = db.scalars(query.order_by(SupportTicket.updated_at.desc(), SupportTicket.id).limit(200))
    return {"items": [_conversation(db, t, now) for t in rows]}


@router.get("/conversations/{ticket_id}")
def conversation(ticket_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _need(_viewer(actor), "Communication (CO), the head of D14, SA and AU see the inbox.")
    t = _ticket(db, ticket_id)
    messages = db.scalars(select(TicketMessage).where(TicketMessage.ticket_id == t.id).order_by(TicketMessage.id))
    grants = db.scalars(select(ChatOversightGrant).where(ChatOversightGrant.ticket_id == t.id)
                        .order_by(ChatOversightGrant.created_at))
    return {**_conversation(db, t, now), "description": t.description,
            "messages": [{"id": m.id, "author_type": m.author_type, "body": m.body, "created_at": _iso(m.created_at)}
                         for m in messages],
            "oversight": [_grant_view(g, t, now) for g in grants]}


@router.post("/conversations/{ticket_id}/claim")
def claim(ticket_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _need(R.CO in actor.roles, "Communication officers (CO) claim conversations.")
    t = _ticket(db, ticket_id)
    if t.status not in OPEN:
        raise _refuse(ErrorCode.CONFLICT, "This conversation is finished.", "ticket_closed")
    with _refusals_roll_back(db):
        done = db.execute(update(SupportTicket).where(SupportTicket.id == t.id, SupportTicket.assignee_id.is_(None))
                          .values(assignee_id=actor.subject, updated_at=now)).rowcount
        db.refresh(t)
        if done != 1 and t.assignee_id != actor.subject:
            raise _refuse(ErrorCode.CONFLICT, "Someone else is already working on this conversation.",
                          "already_claimed", assignee_id=t.assignee_id)
        if done == 1:
            _log(db, "d14.conversation_claimed", actor, t.id, now, before={"assignee_id": None},
                 after={"assignee_id": actor.subject})
    return _conversation(db, t, now)


class AssignBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assignee_id: Id
    reason_code: ReasonCode


@router.post("/conversations/{ticket_id}/assign")
def assign(ticket_id: str, body: AssignBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """DH(D14): to a person holding CS or CO (422 `assignee_not_eligible`)."""
    _need(heads(actor, DEPARTMENT), "Only the head of D14 assigns conversations.")
    t = _ticket(db, ticket_id)
    if t.status not in OPEN:
        raise _refuse(ErrorCode.CONFLICT, "This conversation is finished.", "ticket_closed")
    eligible = db.scalar(select(StaffRoleGrant.id).where(StaffRoleGrant.staff_id == body.assignee_id,
                                                         StaffRoleGrant.role.in_((R.CS.value, R.CO.value))).limit(1))
    if eligible is None:
        raise _refuse(ErrorCode.VALIDATION, "Conversations go to Support (CS) or Communication (CO) staff.",
                      "assignee_not_eligible")
    before = t.assignee_id
    with _refusals_roll_back(db):
        t.assignee_id = body.assignee_id
        t.updated_at = now
        db.flush()
        _log(db, "d14.conversation_assigned", actor, t.id, now, reason_code=body.reason_code,
             before={"assignee_id": before}, after={"assignee_id": body.assignee_id})
    return _conversation(db, t, now)


# --- chat oversight (per case, time-limited, reasoned, logged) ------------------------------------------------------


class OversightBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode
    note: Note | None = None
    minutes: Annotated[int, Field(ge=1, le=120)] | None = None


def _grant_view(g: ChatOversightGrant, ticket: SupportTicket | None, now: datetime) -> dict[str, Any]:
    return {"id": g.id, "ticket_id": g.ticket_id, "job_id": g.job_id, "staff_id": g.staff_id,
            "reason_code": g.reason_code, "note": g.note, "created_at": _iso(g.created_at),
            "expires_at": _iso(g.expires_at), "ended_at": _iso(g.ended_at), "ended_by": g.ended_by,
            "active": _active_grant(g, ticket, now)}


@router.post("/conversations/{ticket_id}/chat-oversight", status_code=201)
def grant_oversight(ticket_id: str, body: OversightBody, actor: AnyStaff, db: DbSession, now: Now,
                    request: Request) -> dict[str, Any]:
    """For the job of an OPEN ticket only (409 `ticket_closed`, 422 `job_link_required`); max
    CHAT_OVERSIGHT_MAX_MINUTES; one active grant per person and job (409 `grant_active`). Never a standing grant."""
    _need(_worker(actor), "Communication (CO) and the head of D14 oversee chats, case by case.")
    t = _ticket(db, ticket_id)
    if t.status not in OPEN:
        raise _refuse(ErrorCode.CONFLICT, "Oversight needs an open support case.", "ticket_closed")
    if t.job_id is None:
        raise _refuse(ErrorCode.VALIDATION, "Oversight needs a support case linked to a job.", "job_link_required")
    limit = request.app.state.settings.chat_oversight_max_minutes
    minutes = min(body.minutes or limit, limit)
    held = [g for g in db.scalars(select(ChatOversightGrant).where(
        ChatOversightGrant.job_id == t.job_id, ChatOversightGrant.staff_id == actor.subject,
        ChatOversightGrant.ended_at.is_(None))) if _aware(g.expires_at) > now]
    if held:
        raise _refuse(ErrorCode.CONFLICT, "You already have an active oversight for this job.", "grant_active",
                      grant_id=held[0].id)
    g = ChatOversightGrant(id=f"cog-{uuid4().hex[:16]}", ticket_id=t.id, job_id=t.job_id, staff_id=actor.subject,
                           reason_code=body.reason_code, note=body.note, created_at=now,
                           expires_at=now + timedelta(minutes=minutes))
    db.add(g)
    db.flush()
    _log(db, "d14.chat_oversight_granted", actor, g.id, now, reason_code=body.reason_code,
         after={"ticket_id": t.id, "job_id": t.job_id, "minutes": minutes})
    return _grant_view(g, t, now)


@router.post("/chat-oversight/{grant_id}/end")
def end_oversight(grant_id: str, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    g = db.get(ChatOversightGrant, grant_id)
    if g is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such oversight grant.", "grant_not_found")
    _need(g.staff_id == actor.subject or heads(actor, DEPARTMENT), "Only the holder or the head of D14 ends it.")
    if g.ended_at is not None:
        raise _refuse(ErrorCode.CONFLICT, "This oversight already ended.", "state_changed")
    g.ended_at, g.ended_by = now, actor.subject
    db.flush()
    _log(db, "d14.chat_oversight_ended", actor, g.id, now)
    return _grant_view(g, db.get(SupportTicket, g.ticket_id), now)


@router.get("/chat-oversight")
def list_oversight(actor: AnyStaff, db: DbSession, now: Now, active: bool = False) -> dict[str, Any]:
    _need(_viewer(actor), "Communication (CO), the head of D14, SA and AU see oversight grants.")
    rows = list(db.scalars(select(ChatOversightGrant).order_by(ChatOversightGrant.created_at.desc()).limit(500)))
    tickets = {t.id: t for t in db.scalars(select(SupportTicket).where(
        SupportTicket.id.in_({g.ticket_id for g in rows})))} if rows else {}
    views = [_grant_view(g, tickets.get(g.ticket_id), now) for g in rows]
    return {"items": [v for v in views if v["active"]] if active else views}


# --- reports: block / no action ------------------------------------------------------------------------------------


class ModerationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["block", "no_action"]
    reason_code: ReasonCode


def _decision_view(d: ChatModerationDecision) -> dict[str, Any]:
    return {"id": d.id, "ticket_id": d.ticket_id, "job_id": d.job_id, "decision": d.decision,
            "reason_code": d.reason_code, "decided_by": d.decided_by, "decided_at": _iso(d.decided_at),
            "lifted_at": _iso(d.lifted_at), "lifted_by": d.lifted_by, "lift_reason": d.lift_reason}


@router.post("/conversations/{ticket_id}/moderation", status_code=201)
def moderate(ticket_id: str, body: ModerationBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    """A conduct or safety report linked to a job (422 `not_a_report`): block the job's chat or no action; one decision
    per report (409 `already_decided`)."""
    _need(_worker(actor), "Communication (CO) and the head of D14 decide chat reports.")
    t = _ticket(db, ticket_id)
    if t.category not in REPORT_CATEGORIES or t.job_id is None:
        raise _refuse(ErrorCode.VALIDATION, "Only a conduct or safety report linked to a job is decided here.",
                      "not_a_report")
    if db.scalar(select(ChatModerationDecision.id).where(ChatModerationDecision.ticket_id == t.id)) is not None:
        raise _refuse(ErrorCode.CONFLICT, "This report was already decided.", "already_decided")
    d = ChatModerationDecision(id=f"cmd-{uuid4().hex[:16]}", ticket_id=t.id, job_id=t.job_id, decision=body.decision,
                               reason_code=body.reason_code, decided_by=actor.subject, decided_at=now)
    with _refusals_roll_back(db):
        db.add(d)
        db.flush()
        _log(db, f"d14.chat_{'blocked' if body.decision == 'block' else 'report_no_action'}", actor, d.id, now,
             reason_code=body.reason_code, after={"ticket_id": t.id, "job_id": t.job_id})
    return _decision_view(d)


class LiftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: ReasonCode


@router.post("/chat-moderation/{decision_id}/lift")
def lift(decision_id: str, body: LiftBody, actor: AnyStaff, db: DbSession, now: Now) -> dict[str, Any]:
    _need(heads(actor, DEPARTMENT), "Only the head of D14 lifts a chat block.")
    d = db.get(ChatModerationDecision, decision_id)
    if d is None:
        raise _refuse(ErrorCode.NOT_FOUND, "No such decision.", "decision_not_found")
    if d.decision != "block" or d.lifted_at is not None:
        raise _refuse(ErrorCode.CONFLICT, "Only an active block is lifted.", "state_changed")
    if d.decided_by == actor.subject:
        raise _refuse(ErrorCode.CONFLICT, "The person who blocked never lifts the block.", "separation_of_duties")
    d.lifted_at, d.lifted_by, d.lift_reason = now, actor.subject, body.reason_code
    db.flush()
    _log(db, "d14.chat_block_lifted", actor, d.id, now, reason_code=body.reason_code)
    return _decision_view(d)


# --- service realm (Functions asks before showing a chat to staff, and before accepting a chat message) --------------


@internal_router.get("/status")
def chat_status(caller: InternalService, db: DbSession, now: Now,
                job_id: Annotated[str, Query(min_length=1, max_length=64)],
                staff_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None) -> dict[str, Any]:
    """`{job_id, blocked, oversight: {grant_id, expires_at} | null}`. A use of a grant is audited."""
    out: dict[str, Any] = {"job_id": job_id, "blocked": chat_blocked(db, job_id), "oversight": None}
    if staff_id is not None:
        for g in db.scalars(select(ChatOversightGrant).where(ChatOversightGrant.job_id == job_id,
                                                             ChatOversightGrant.staff_id == staff_id)):
            if _active_grant(g, db.get(SupportTicket, g.ticket_id), now):
                out["oversight"] = {"grant_id": g.id, "expires_at": _iso(g.expires_at)}
                _log(db, "d14.chat_oversight_used", f"service:{caller.name}", g.id, now,
                     after={"staff_id": staff_id, "job_id": job_id})
                break
    return out
