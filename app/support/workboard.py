"""T-I (contract E-122, E-123): "My work" (what needs ME now, across kinds) and the command centre (counts and MVP KPIs).

    GET /operations/my-work?limit=&offset=       any staff: the items of the roles they hold, most urgent first
    GET /operations/command-center               SA, DH, AU: per-department counts and the MVP KPIs (finance only for SA, AU,
                                                 FA, FO and the head of D7)

Every item is `{kind, ref, title, since, sla_due_at, sla_state: ok / warning / breached / none}`. Read only."""

from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.staff_roles import StaffActor, acts_as_head_of, require_staff_role
from app.core.clock import Now
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.onboarding.models import ApplicationStatus, WorkerApplication
from app.payments.models import Payment
from app.payouts.models import PayoutBatch
from app.refunds.models import RefundRequest, RequestState
from app.service_area.status_models import ChangeState, ServiceAreaStatusChange
from app.sos.models import SosAlert
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.support import service
from app.support.models import SupportTicket, TicketStatus
from app.training.models import WorkerTrainingAssignment
from app.workers.dependencies import DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/operations", tags=["operations"])
AnyStaff = Annotated[StaffActor, Depends(require_staff_role(*[r for r in R]))]
Overview = Annotated[StaffActor, Depends(require_staff_role(R.SA, R.DH, R.AU))]
KYC_SLA = timedelta(hours=48)  # KYC decision <= 2 business days (decided baseline; calendar approximation)
ASSIGNMENT_TARGET = timedelta(minutes=10)  # assignment target 10 minutes from release (contract E-50)
WARNING = 0.8
RANK = {"breached": 0, "warning": 1, "ok": 2, "none": 3}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _aware(value).astimezone(UTC).isoformat()


def _state(since: datetime, due: datetime | None, now: datetime) -> str:
    if due is None:
        return "none"
    since, due, now = _aware(since), _aware(due), _aware(now)
    if now > due:
        return "breached"
    return "warning" if (now - since) >= (due - since) * WARNING else "ok"


def _item(kind: str, ref: str, title: str, since: datetime, due: datetime | None, now: datetime) -> dict[str, Any]:
    return {"kind": kind, "ref": ref, "title": title, "since": _iso(since), "sla_due_at": _iso(due),
            "sla_state": _state(since, due, now)}


def _roles(actor: StaffActor, *wanted: R) -> bool:
    return bool(actor.roles & set(wanted))


def my_work_items(db: Session, actor: StaffActor, now: datetime, ack_minutes: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    head = lambda d: acts_as_head_of(actor, d)  # noqa: E731
    if _roles(actor, R.CS) or head(Department.D9):
        for t in db.scalars(select(SupportTicket).where(SupportTicket.status.in_((TicketStatus.OPEN.value,
                                                                                 TicketStatus.PENDING.value)))):
            if head(Department.D9) or t.assignee_id in (None, actor.subject):
                items.append(_item("ticket", t.id, f"{t.category}: {t.subject}", t.created_at, service.sla_due_at(t), now))
    if _roles(actor, R.VO) or head(Department.D11):
        for a in db.scalars(select(WorkerApplication).where(WorkerApplication.status.in_((
                ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value)))):
            items.append(_item("kyc_review", a.id, f"KYC application ({a.status})", a.created_at, a.created_at + KYC_SLA, now))
    if _roles(actor, R.TR):
        for t in db.scalars(select(WorkerTrainingAssignment).where(
                WorkerTrainingAssignment.status == "assessment_required")):
            items.append(_item("training_assessment", t.id, "Training waits for its assessment",
                               t.assessment_ready_at or t.updated_at, None, now))
    if _roles(actor, R.IO, R.OC) or head(Department.D4):
        for j in db.scalars(select(Job).where(Job.status == JobStatus.READY_FOR_DISPATCH.value,
                                              Job.assigned_worker_id.is_(None))):
            items.append(_item("stuck_job", j.id, "Waiting for a partner", j.updated_at, j.updated_at + ASSIGNMENT_TARGET, now))
        for pid, job_id, kind, expires in db.execute(
                select(Payment.id, Payment.job_id, Payment.kind, Payment.expires_at).where(
                    Payment.kind.in_(("balance", "extra")), Payment.status == "created", Payment.expires_at <= now)):
            items.append(_item("balance_order_expired", pid, f"The {kind} order of {job_id} expired unpaid",
                               expires, None, now))
        for w in db.scalars(select(Worker).where(Worker.active.is_(False), Worker.auth_subject.is_not(None))):
            from app.gates.service import latest_decision

            d5 = latest_decision(db, w.auth_subject or "", 5)
            if d5 is not None and d5.outcome == "passed":
                items.append(_item("activation", w.id, "Partner passed training: awaiting activation (gate 6)",
                                   d5.decided_at, None, now))
    if _roles(actor, R.IO, R.OC, R.CS) or head(Department.D4):
        for s in db.scalars(select(SosAlert).where(SosAlert.status.in_(("open", "acknowledged")))):
            ack_due = _aware(s.created_at) + timedelta(minutes=ack_minutes) if s.acknowledged_at is None else None
            items.append(_item("sos", f"sos-{s.id}", "SOS on a job", s.created_at, ack_due, now))
    if _roles(actor, R.FA) or head(Department.D7):
        for r in db.scalars(select(RefundRequest).where(RefundRequest.state == RequestState.PENDING.value)):
            items.append(_item("refund_approval", r.id, f"Refund of {r.amount_minor} waits for a second person",
                               r.requested_at, None, now))
        for b in db.scalars(select(PayoutBatch).where(PayoutBatch.state == "pending")):
            items.append(_item("payout_approval", f"pb-{b.id}", f"Payout batch of week {b.week} waits for approval",
                               b.proposed_at, None, now))
    if _roles(actor, R.SA):
        for c in db.scalars(select(ServiceAreaStatusChange).where(ServiceAreaStatusChange.state.in_((
                ChangeState.PENDING.value, ChangeState.UNCONFIRMED.value)))):
            items.append(_item("pincode_approval", f"ps-{c.id}", f"{c.pincode} {c.product}: {c.from_status} -> "
                               f"{c.to_status}", c.proposed_at, c.confirm_by, now))
    items.sort(key=lambda i: (RANK[i["sla_state"]], i["sla_due_at"] or "9999", i["since"] or ""))
    return items


@router.get("/my-work")
def my_work(request: Request, actor: AnyStaff, db: DbSession, now: Now,
            limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    items = my_work_items(db, actor, now, request.app.state.settings.sos_ack_minutes)
    return {"items": items[offset:offset + limit], "limit": limit, "offset": offset, "total": len(items),
            "has_more": offset + limit < len(items)}


def _median_minutes(deltas: list[timedelta]) -> float | None:
    return round(median(d.total_seconds() for d in deltas) / 60, 1) if deltas else None


def _time_to_assign(db: Session, now: datetime) -> float | None:
    since = now - timedelta(days=7)
    events = db.execute(select(JobEvent.job_id, JobEvent.event_type, JobEvent.created_at).where(
        JobEvent.event_type.in_(("dispatch_ready", "accepted")), JobEvent.created_at >= since)).all()
    ready: dict[str, datetime] = {}
    accepted: dict[str, datetime] = {}
    for job_id, kind, at in events:
        (ready if kind == "dispatch_ready" else accepted).setdefault(job_id, _aware(at))
    return _median_minutes([accepted[j] - ready[j] for j in accepted if j in ready and accepted[j] >= ready[j]])


@router.get("/command-center")
def command_center(request: Request, actor: Overview, db: DbSession, now: Now) -> dict[str, Any]:
    ack_minutes = request.app.state.settings.sos_ack_minutes

    def count(model: Any, *where: Any) -> int:
        return db.scalar(select(func.count()).select_from(model).where(*where)) or 0

    tickets = list(db.scalars(select(SupportTicket).where(SupportTicket.status.in_((
        TicketStatus.OPEN.value, TicketStatus.PENDING.value)))))
    states = [service.sla_state(t, now) for t in tickets]
    open_sos = list(db.scalars(select(SosAlert).where(SosAlert.status.in_(("open", "acknowledged")))))
    in_flight = (JobStatus.ACCEPTED.value, JobStatus.EN_ROUTE.value, JobStatus.ARRIVED.value,
                 JobStatus.SCOPE_CONFIRMED.value, JobStatus.IN_PROGRESS.value)
    sos_acks = [_aware(s.acknowledged_at) - _aware(s.created_at) for s in db.scalars(select(SosAlert).where(
        SosAlert.acknowledged_at.is_not(None), SosAlert.created_at >= now - timedelta(days=7)))]
    refunds_waiting = count(RefundRequest, RefundRequest.state == RequestState.PENDING.value)
    out: dict[str, Any] = {
        "generated_at": _iso(now),
        "departments": {
            "D4": {"name": "Instant Services Operations",
                   "jobs_waiting_for_a_partner": count(Job, Job.status == JobStatus.READY_FOR_DISPATCH.value),
                   "jobs_in_flight": count(Job, Job.status.in_(in_flight)),
                   "open_sos": len(open_sos),
                   "sos_unacknowledged_past_target": sum(1 for s in open_sos if s.acknowledged_at is None and
                                                         _aware(now) > _aware(s.created_at) + timedelta(minutes=ack_minutes))},
            "D9": {"name": "Customer Support", "tickets_open": len(tickets),
                   "tickets_past_sla": states.count("breached"), "tickets_in_warning": states.count("warning")},
            "D11": {"name": "HR, Verification & Compliance", "applications_waiting": count(
                WorkerApplication, WorkerApplication.status.in_((ApplicationStatus.SUBMITTED.value,
                                                                 ApplicationStatus.UNDER_REVIEW.value)))},
        },
        "kpis": {"time_to_assign_minutes_median_7d": _time_to_assign(db, now),
                 "sos_ack_minutes_median_7d": _median_minutes(sos_acks), "refunds_waiting": refunds_waiting,
                 "tickets_past_sla": states.count("breached")},
    }
    if _roles(actor, R.SA, R.AU) or acts_as_head_of(actor, Department.D7):  # finance figures (P4 r36)
        out["departments"]["D7"] = {"name": "Payments & Finance", "refund_requests_pending": refunds_waiting,
                                    "payout_batches_pending": count(PayoutBatch, PayoutBatch.state == "pending")}
    settings = request.app.state.settings
    if settings.kpi_reports_enabled:  # S1-T5 (CR-B-F1-5, R1 section 6): additive keys, absent while off
        warn = timedelta(minutes=settings.command_center_warn_minutes)
        dues = _due_times(db, now, ack_minutes, "D7" in out["departments"])
        from app.reconciliation.kpis import latest

        for code, block in out["departments"].items():
            mine = [_aware(d) for d in dues.get(code, [])]
            block["health"] = ("breach" if any(d < _aware(now) for d in mine) else
                               "warn" if any(d <= _aware(now) + warn for d in mine) else "ok")
            block["kpis"] = latest(db, code)
    return out


def _due_times(db: Session, now: datetime, ack_minutes: int, finance: bool) -> dict[str, list[datetime]]:
    """The SLA due time of every open item per department: past due = `breach`; due within
    COMMAND_CENTER_WARN_MINUTES = `warn`."""
    from app.reconciliation.models import ReconciliationGap

    dues: dict[str, list[datetime]] = {
        "D4": [j + ASSIGNMENT_TARGET for j in db.scalars(select(Job.updated_at).where(
            Job.status == JobStatus.READY_FOR_DISPATCH.value, Job.assigned_worker_id.is_(None)))]
        + [_aware(s) + timedelta(minutes=ack_minutes) for s in db.scalars(select(SosAlert.created_at).where(
            SosAlert.status.in_(("open", "acknowledged")), SosAlert.acknowledged_at.is_(None)))],
        "D9": [due for t in db.scalars(select(SupportTicket).where(SupportTicket.status.in_((
            TicketStatus.OPEN.value, TicketStatus.PENDING.value)))) if (due := service.sla_due_at(t)) is not None],
        "D11": [a + KYC_SLA for a in db.scalars(select(WorkerApplication.created_at).where(
            WorkerApplication.status.in_((ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value))))],
    }
    if finance:  # reconciliation gaps are due one day after they were found (P4 D7 "open > 1 day")
        dues["D7"] = [g + timedelta(days=1) for g in db.scalars(select(ReconciliationGap.created_at).where(
            ReconciliationGap.status == "open"))]
    return dues
