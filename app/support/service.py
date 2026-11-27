"""T-I (contract E-124/E-125): ticket rules and the SLA clock.

SLA (decided baselines, all settings): first staff reply <= 2 BUSINESS hours (business hours Mon to Sat 09:00 to 18:00 IST,
PROPOSED, the owner confirms), a `safety` ticket <= 15 minutes (calendar), resolution <= 48 hours (calendar). The warning is at
80% of the time to the due moment; at 100% the ticket is breached. No grace period."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.support.models import SupportTicket, TicketCategory, TicketMessage, TicketStatus

IST = timezone(timedelta(hours=5, minutes=30))
WARNING_FRACTION = 0.8


@dataclass(frozen=True)
class Sla:
    first_response_business_hours: int = 2
    resolution_hours: int = 48
    safety_minutes: int = 15
    business_start_hour: int = 9
    business_end_hour: int = 18
    business_days: int = 6  # Monday = 0 ... Saturday = 5


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def add_business_hours(start: datetime, hours: float, sla: Sla) -> datetime:
    """`start` plus `hours` of BUSINESS time (IST window, working days only), returned in UTC."""
    moment = _aware(start).astimezone(IST)
    remaining = timedelta(hours=hours)
    for _ in range(60):  # at most two months ahead: a bound, never reached with sane settings
        if moment.weekday() < sla.business_days:
            opens = moment.replace(hour=sla.business_start_hour, minute=0, second=0, microsecond=0)
            closes = moment.replace(hour=sla.business_end_hour, minute=0, second=0, microsecond=0)
            if moment < opens:
                moment = opens
            if moment < closes:
                available = closes - moment
                if remaining <= available:
                    return (moment + remaining).astimezone(UTC)
                remaining -= available
        moment = (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (_aware(start) + timedelta(days=60)).astimezone(UTC)


def due_times(category: str, created: datetime, sla: Sla) -> tuple[datetime, datetime]:
    first = (_aware(created) + timedelta(minutes=sla.safety_minutes) if category == TicketCategory.SAFETY.value
             else add_business_hours(created, sla.first_response_business_hours, sla))
    return first, _aware(created) + timedelta(hours=sla.resolution_hours)


def sla_due_at(t: SupportTicket) -> datetime | None:
    """The moment that matters now: the first reply, then the resolution; none once the ticket is resolved or closed."""
    if t.status in (TicketStatus.RESOLVED.value, TicketStatus.CLOSED.value):
        return None
    return _aware(t.first_response_due_at if t.first_response_at is None else t.resolution_due_at)


def sla_state(t: SupportTicket, now: datetime) -> str:
    due = sla_due_at(t)
    if due is None:
        return "ok"
    created = _aware(t.created_at)
    if _aware(now) > due:
        return "breached"
    return "warning" if (_aware(now) - created) >= (due - created) * WARNING_FRACTION else "ok"


def create(db: Session, *, owner_type: str, owner_id: str, job_id: str | None, category: TicketCategory, subject: str,
           description: str, created_by: str, key: str | None, now: datetime, sla: Sla) -> tuple[SupportTicket, bool]:
    """(ticket, created). A replay of the same owner and key answers the original ticket."""
    if key is not None:
        existing = db.scalar(select(SupportTicket).where(
            SupportTicket.owner_type == owner_type, SupportTicket.owner_id == owner_id,
            SupportTicket.idempotency_key == key))
        if existing is not None:
            if (existing.category, existing.description, existing.job_id) != (category.value, description, job_id):
                raise ApiError(ErrorCode.CONFLICT, "This idempotency key was used for a different request.",
                               details={"reason": "idempotency_key_reused"})
            return existing, False
    first, resolution = due_times(category.value, now, sla)
    ticket = SupportTicket(
        id=f"tk-{uuid4().hex}", owner_type=owner_type, owner_id=owner_id, job_id=job_id, category=category.value,
        subject=subject[:120], description=description, status=TicketStatus.OPEN.value, created_by=created_by,
        idempotency_key=key, first_response_due_at=first, resolution_due_at=resolution, created_at=now, updated_at=now)
    try:
        with db.begin_nested():
            db.add(ticket)
            db.flush()
    except IntegrityError:  # a concurrent identical create: the unique key keeps the first
        winner = db.scalar(select(SupportTicket).where(
            SupportTicket.owner_type == owner_type, SupportTicket.owner_id == owner_id,
            SupportTicket.idempotency_key == key))
        if winner is None:
            raise
        return winner, False
    return ticket, True


def load(db: Session, ticket_id: str, *, lock: bool = False) -> SupportTicket:
    query = select(SupportTicket).where(SupportTicket.id == ticket_id)
    ticket = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if ticket is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Ticket not found.")
    return ticket


def messages(db: Session, ticket_id: str) -> list[TicketMessage]:
    return list(db.scalars(select(TicketMessage).where(TicketMessage.ticket_id == ticket_id).order_by(TicketMessage.id)))


def add_message(db: Session, ticket: SupportTicket, author_type: str, author_id: str, body: str,
                now: datetime) -> TicketMessage:
    if ticket.status == TicketStatus.CLOSED.value:
        raise ApiError(ErrorCode.CONFLICT, "This ticket is closed.", details={"reason": "ticket_closed"})
    message = TicketMessage(ticket_id=ticket.id, author_type=author_type, author_id=author_id, body=body, created_at=now)
    db.add(message)
    if author_type == "staff" and ticket.first_response_at is None:
        ticket.first_response_at = now  # the first-response SLA is met by the first staff reply
    if author_type == "staff" and ticket.status == TicketStatus.OPEN.value:
        ticket.status = TicketStatus.PENDING.value  # waiting for the owner
    elif author_type != "staff" and ticket.status in (TicketStatus.PENDING.value, TicketStatus.RESOLVED.value):
        ticket.status, ticket.resolved_at = TicketStatus.OPEN.value, None  # the owner answered: back in the queue
    ticket.updated_at = now
    db.flush()
    return message


def set_status(db: Session, ticket: SupportTicket, status: TicketStatus, now: datetime) -> SupportTicket:
    if ticket.status == TicketStatus.CLOSED.value and status is not TicketStatus.CLOSED:
        raise ApiError(ErrorCode.CONFLICT, "This ticket is closed.", details={"reason": "ticket_closed"})
    ticket.status, ticket.updated_at = status.value, now
    ticket.resolved_at = now if status in (TicketStatus.RESOLVED, TicketStatus.CLOSED) else None
    db.flush()
    return ticket
