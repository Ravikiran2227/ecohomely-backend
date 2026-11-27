"""Instant Cycle 3: computed Operations alerts (INSTANT_OPERATIONS_ALERTS_ENABLED).

    GET /operations/alerts

Read-only: every alert is derived from current state on each request;
nothing is stored and nothing is sent (who is alerted out of hours is an
Owner decision). At most `PER_KIND` items per kind, oldest first."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, PrivateAttr, StringConstraints, field_serializer
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dev_actors import OperationsActor
from app.autodispatch.models import DispatchAttempt
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.extra_work.models import ExtraWorkItem, ExtraWorkStatus
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.notifications.models import DeliveryStatus, Notification
from app.onboarding.models import ApplicationStatus, WorkerApplication
from app.payments.models import Payment
from app.workers.dependencies import DbSession

PER_KIND = 50
READY_STALE = timedelta(minutes=30)
REQUESTED_STALE = timedelta(minutes=30)
EXTRA_WORK_STALE = timedelta(minutes=15)
APPLICATION_STALE = timedelta(hours=24)

Severity = Literal["high", "medium", "low"]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class AlertItem(BaseModel):
    kind: str
    severity: Severity
    job_id: str | None = None
    reference_id: str | None = None
    since: datetime
    message: str
    # Cycle 4: a stable stand-in for `since` in the alert key when the
    # condition has no recorded start (a scheduler task that never finished:
    # `since` is then "now" for display only). Never serialized.
    _key_since: str | None = PrivateAttr(default=None)

    @field_serializer("since")
    def _utc(self, value: datetime) -> str:
        return _aware(value).astimezone(UTC).isoformat()


class AlertsResponse(BaseModel):
    generated_at: datetime
    items: list[AlertItem]

    @field_serializer("generated_at")
    def _utc(self, value: datetime) -> str:
        return _aware(value).astimezone(UTC).isoformat()


@dataclass(frozen=True)
class _Latest:
    job_id: str
    outcome: str
    reason: str | None
    created_at: datetime


SCHEDULER_FAILING_AFTER = 3


def _scheduler_alerts(db: Session, now: datetime, settings: object) -> list[AlertItem]:
    """Cycle 4: a scheduler task that never ran / stopped running, or keeps failing."""
    from app.scheduler.runner import status

    items: list[AlertItem] = []
    for task in status(db, settings, now):
        if not task["enabled"]:
            continue
        if task["stale"]:
            stale = AlertItem(kind="scheduler_stale", severity="high", reference_id=task["task"],
                              since=task["last_finished_at"] or now,
                              message=f"Scheduler task {task['task']} has not run on time. Is the scheduler "
                                      f"process running?")
            if task["last_finished_at"] is None:
                # Never finished: one stable key, so an acknowledgement sticks and
                # escalation happens once (not a new alert on every read).
                stale._key_since = "never"
            items.append(stale)
        if task["consecutive_failures"] >= SCHEDULER_FAILING_AFTER:
            items.append(AlertItem(kind="scheduler_failing", severity="high", reference_id=task["task"],
                                   since=task["last_started_at"] or now,
                                   message=f"Scheduler task {task['task']} failed {task['consecutive_failures']} "
                                           f"times in a row ({task['last_error_type'] or 'problems reported'})."))
    return items


def _latest_attempts(db: Session, job_ids: list[str]) -> dict[str, _Latest]:
    if not job_ids:
        return {}
    newest = (select(DispatchAttempt.job_id, func.max(DispatchAttempt.id).label("id"))
              .where(DispatchAttempt.job_id.in_(job_ids)).group_by(DispatchAttempt.job_id).subquery())
    rows = db.execute(select(DispatchAttempt).join(newest, and_(DispatchAttempt.id == newest.c.id))).scalars()
    return {r.job_id: _Latest(r.job_id, r.outcome, r.reason, r.created_at) for r in rows}


def compute(db: Session, now: datetime, settings: object | None = None) -> list[AlertItem]:
    items: list[AlertItem] = []
    if settings is not None and getattr(settings, "instant_sos_enabled", False):
        from app.sos.service import board_alerts  # T2-M5 (Session T2, owner-approved edit): open SOS, first

        items += [AlertItem(**alert) for alert in board_alerts(db)]
    if settings is not None and getattr(settings, "instant_scheduler_enabled", False):
        items += _scheduler_alerts(db, now, settings)  # Cycle 4 (contract §4)
    ready = list(db.scalars(select(Job).where(Job.status == JobStatus.READY_FOR_DISPATCH.value,
                                              Job.assigned_worker_id.is_(None))
                            .order_by(Job.updated_at).limit(500)))
    latest = _latest_attempts(db, [j.id for j in ready])
    for kind, severity, outcome, reason, text in (
            ("dispatch_no_candidate", "high", "no_candidate", None, "No eligible, available worker for this job."),
            ("dispatch_attempts_exhausted", "high", "skipped", "attempt_limit",
             "Automatic dispatch stopped after the maximum number of offers. Assign a worker manually.")):
        hits = [j for j in ready if (a := latest.get(j.id)) and a.outcome == outcome
                and (reason is None or a.reason == reason)]
        items += [AlertItem(kind=kind, severity=severity, job_id=j.id, since=latest[j.id].created_at, message=text)
                  for j in hits[:PER_KIND]]
    flagged = {i.job_id for i in items}
    stale = [j for j in ready if j.id not in flagged and _aware(j.updated_at) <= now - READY_STALE]
    items += [AlertItem(kind="ready_for_dispatch_stale", severity="medium", job_id=j.id, since=j.updated_at,
                        message="Waiting for dispatch for more than 30 minutes.") for j in stale[:PER_KIND]]
    requested = db.scalars(select(Job).where(Job.status == JobStatus.REQUESTED.value,
                                             Job.updated_at <= now - REQUESTED_STALE)
                           .order_by(Job.updated_at).limit(PER_KIND))
    items += [AlertItem(kind="requested_awaiting_validation", severity="medium", job_id=j.id, since=j.updated_at,
                        message="A customer booking is waiting for validation for more than 30 minutes.")
              for j in requested]
    overdue = db.execute(select(Payment.id, Payment.job_id, Payment.expires_at).join(Job, Job.id == Payment.job_id)
                         .where(Job.status == JobStatus.PAYMENT_PENDING.value, Payment.status == "created",
                                Payment.expires_at <= now).order_by(Payment.expires_at).limit(PER_KIND))
    items += [AlertItem(kind="payment_pending_overdue", severity="medium", job_id=job_id, reference_id=pid,
                        since=expires, message="An unpaid booking is past its payment expiry; is the expiry run "
                                               "scheduled?") for pid, job_id, expires in overdue]
    # T-M3 (contract E-72, D5): a balance or extra order the customer did not pay within its 15 minutes. The customer can
    # have it re-issued (GET /customer/jobs/{id}/payment); until paid, the partner cannot start (balance) / the extra is
    # not payable. Staff see it here (and as a My work item, E-122).
    unpaid = db.execute(select(Payment.id, Payment.job_id, Payment.kind, Payment.expires_at)
                        .join(Job, Job.id == Payment.job_id)
                        .where(Payment.kind.in_(("balance", "extra")), Payment.status == "created",
                               Payment.expires_at <= now,
                               Job.status.in_((JobStatus.ARRIVED.value, JobStatus.SCOPE_CONFIRMED.value,
                                               JobStatus.IN_PROGRESS.value, JobStatus.CHECKLIST_COMPLETED.value)))
                        .order_by(Payment.expires_at).limit(PER_KIND))
    items += [AlertItem(kind="balance_order_expired", severity="medium", job_id=job_id, reference_id=pid,
                        since=expires, message=f"The {kind} payment order expired unpaid (15 minutes); the customer "
                                               "can ask for a new one.") for pid, job_id, kind, expires in unpaid]
    pending_work = db.scalars(select(ExtraWorkItem).where(ExtraWorkItem.status == ExtraWorkStatus.PROPOSED.value,
                                                          ExtraWorkItem.created_at <= now - EXTRA_WORK_STALE)
                              .order_by(ExtraWorkItem.created_at).limit(PER_KIND))
    items += [AlertItem(kind="extra_work_pending", severity="low", job_id=x.job_id, reference_id=x.id,
                        since=x.created_at, message="Extra work has waited for the customer's decision for more than "
                                                    "15 minutes.") for x in pending_work]
    waiting = db.scalars(select(WorkerApplication).where(
        WorkerApplication.status.in_([ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value]),
        WorkerApplication.created_at <= now - APPLICATION_STALE).order_by(WorkerApplication.created_at).limit(PER_KIND))
    items += [AlertItem(kind="worker_application_waiting", severity="low", reference_id=a.id, since=a.created_at,
                        message="A worker application has waited for review for more than 24 hours.") for a in waiting]
    failed, oldest = db.execute(select(func.count(), func.min(Notification.created_at)).where(
        Notification.delivery_status == DeliveryStatus.FAILED.value)).one()
    if failed:
        items.append(AlertItem(kind="notification_failed", severity="medium", since=oldest,
                               message=f"{failed} notification(s) could not be delivered."))
    return items


dev_operations_router = APIRouter(prefix="/dev/operations/alerts", tags=["dev operations"])


def get_alerts(request: Request, _: OperationsActor, db: DbSession, now: Now) -> AlertsResponse:
    return AlertsResponse(generated_at=now, items=compute(db, now, request.app.state.settings))


dev_operations_router.add_api_route("", get_alerts, methods=["GET"], response_model=AlertsResponse)


# --- Cycle 4: alert board with acknowledgement (INSTANT_ALERT_ACKS_ENABLED; contract §5.2) ----------------------


class Acknowledgement(BaseModel):
    by: str
    at: datetime
    note: str | None

    @field_serializer("at")
    def _utc(self, value: datetime) -> str:
        return _aware(value).astimezone(UTC).isoformat()


class BoardItem(AlertItem):
    key: str
    acknowledged: bool
    acknowledgement: Acknowledgement | None
    escalated_at: datetime | None

    @field_serializer("escalated_at")
    def _utc_escalated(self, value: datetime | None) -> str | None:
        return None if value is None else _aware(value).astimezone(UTC).isoformat()


class BoardResponse(AlertsResponse):
    items: list[BoardItem]  # type: ignore[assignment]
    counts: dict[str, int]


class AcknowledgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None


def board(db: Session, now: datetime, settings: object) -> BoardResponse:
    from app.alerts.escalation import acknowledgements, escalations, key_of

    acked, escalated = acknowledgements(db), escalations(db)
    items = []
    for item in compute(db, now, settings):
        key = key_of(item)
        ack, esc = acked.get(key), escalated.get(key)
        items.append(BoardItem(**item.model_dump(), key=key, acknowledged=ack is not None,
                               acknowledgement=Acknowledgement(by=ack.acknowledged_by, at=ack.created_at, note=ack.note)
                               if ack else None, escalated_at=esc.created_at if esc else None))
    counts = {s: sum(1 for i in items if i.severity == s) for s in ("high", "medium", "low")}
    counts["unacknowledged"] = sum(1 for i in items if not i.acknowledged)
    return BoardResponse(generated_at=now, items=items, counts=counts)


board_router = APIRouter(prefix="/dev/operations/alert-board", tags=["dev operations"])


@board_router.get("", response_model=BoardResponse)
def get_board(request: Request, _: OperationsActor, db: DbSession, now: Now) -> BoardResponse:
    return board(db, now, request.app.state.settings)


@board_router.post("/acknowledgements", response_model=BoardItem, status_code=201)
def acknowledge(body: AcknowledgeRequest, request: Request, response: Response, actor: OperationsActor,
                db: DbSession, now: Now) -> BoardItem:
    """201 acknowledged; 200 already acknowledged (the first acknowledgement stands);
    404 `alert_not_active` when no current alert has this key."""
    from app.alerts.models import AlertAcknowledgement

    current = {i.key: i for i in board(db, now, request.app.state.settings).items}
    item = current.get(body.key)
    if item is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No active alert has this key (it may have cleared).",
                       details={"reason": "alert_not_active"})
    if item.acknowledged:
        response.status_code = 200
        return item
    if item.kind.startswith("sos"):  # REVIEW_S1 H7 (Session T2, owner-approved SOS edit): SOS responders only
        from app.sos.service import BOARD_KINDS, ensure_board_responder

        if item.kind in BOARD_KINDS:
            ensure_board_responder(db, request, kind=item.kind, reference_id=item.reference_id, actor=actor.subject,
                                   now=now)
    try:
        with db.begin_nested():
            db.add(AlertAcknowledgement(alert_key=body.key, kind=item.kind, acknowledged_by=actor.subject,
                                        note=body.note, created_at=now))
    except IntegrityError:  # a concurrent acknowledgement won
        response.status_code = 200
    if item.kind == "sos":  # T2-M5 (Session T2, owner-approved edit): E-104 acknowledges the SOS itself
        from app.sos.service import acknowledged_on_board

        acknowledged_on_board(db, reference_id=item.reference_id, actor=actor.subject, now=now)
    current_after = {i.key: i for i in board(db, now, request.app.state.settings).items}
    if body.key not in current_after:  # an acknowledged SOS leaves the board's open set: answer with the item as acked
        return item.model_copy(update={"acknowledged": True, "acknowledgement": Acknowledgement(
            by=actor.subject, at=now, note=body.note)})
    return next(i for i in board(db, now, request.app.state.settings).items if i.key == body.key)
