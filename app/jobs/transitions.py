"""Authoritative job transitions (remote mode).

The allowed moves are the Worker App's `JobStatusTransition` map. Anything
else is a 409 `conflict`. Which *principal* may request a move is decided
by the caller: the worker routes only reach IN_PROGRESS ->
CHECKLIST_COMPLETED -> EVIDENCE_SUBMITTED; customer confirmation and
quality outcomes go through `app/dev/decisions_router.py`.

Every status write goes through `compare_and_set`, which also appends the
job event for it (`app/jobs/events.py`) in the same transaction.
"""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.orm import Session

from app.auth.dependencies import ensure_worker_owns
from app.auth.identity import AuthenticatedWorker
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.events import EVENT_TYPE_BY_TARGET, JobActor, JobEventType, record_job_event
from app.jobs.models import Job

# target status -> statuses it may be reached from
ALLOWED_FROM: dict[JobStatus, frozenset[JobStatus]] = {
    # Backend-only, never a worker route: a dispatched job's offer was
    # rejected/expired (Module 29, `app/offers/service.reopen_for_dispatch`),
    # or operations released a pre-assigned job still awaiting acceptance
    # (Modules 42/43, `app/jobs/release.py`), or operations released a
    # validated customer job into the queue (Module 54).
    JobStatus.READY_FOR_DISPATCH: frozenset({JobStatus.OFFERED, JobStatus.ASSIGNED, JobStatus.VALIDATED}),
    # Backend-only: operations validated a customer's request (Module 54).
    JobStatus.VALIDATED: frozenset({JobStatus.REQUESTED}),
    JobStatus.OFFERED: frozenset({JobStatus.READY_FOR_DISPATCH}),  # dispatch (Module 25)
    # T-M2 (E-93): staff assign a queued job directly to one partner (`DispatchService.assign_directly`); the partner
    # then accepts (ACCEPTED is reachable from ASSIGNED) or staff release it (`app/jobs/release.py`).
    JobStatus.ASSIGNED: frozenset({JobStatus.READY_FOR_DISPATCH}),
    JobStatus.ACCEPTED: frozenset({JobStatus.OFFERED, JobStatus.ASSIGNED}),
    JobStatus.EN_ROUTE: frozenset({JobStatus.ACCEPTED}),
    JobStatus.ARRIVED: frozenset({JobStatus.EN_ROUTE}),
    JobStatus.SCOPE_CONFIRMED: frozenset({JobStatus.ARRIVED}),
    JobStatus.IN_PROGRESS: frozenset({JobStatus.SCOPE_CONFIRMED}),
    JobStatus.CHECKLIST_COMPLETED: frozenset({JobStatus.IN_PROGRESS}),
    JobStatus.EVIDENCE_SUBMITTED: frozenset({JobStatus.CHECKLIST_COMPLETED}),
    JobStatus.CUSTOMER_CONFIRMATION: frozenset({JobStatus.EVIDENCE_SUBMITTED}),
    JobStatus.QUALITY_REVIEW: frozenset({JobStatus.CUSTOMER_CONFIRMATION}),
    JobStatus.COMPLETED: frozenset({JobStatus.QUALITY_REVIEW}),
    JobStatus.RE_CLEAN_REQUIRED: frozenset({JobStatus.QUALITY_REVIEW}),
    # Instant Cycle 2 (Migration Batch A), backend-only, never a worker route:
    # payment confirmed (`app/payments/service.py`);
    JobStatus.REQUESTED: frozenset({JobStatus.PAYMENT_PENDING}),
    # cancelled before the visit started, by the customer or Operations
    # (`app/cancellations/service.py`);
    JobStatus.CANCELLED: frozenset({
        JobStatus.PAYMENT_PENDING, JobStatus.REQUESTED, JobStatus.VALIDATED, JobStatus.READY_FOR_DISPATCH,
        JobStatus.OFFERED, JobStatus.ASSIGNED, JobStatus.ACCEPTED}),
    # the customer was absent once the professional was on the way / on site
    # (Operations-confirmed).
    JobStatus.NO_SHOW: frozenset({JobStatus.EN_ROUTE, JobStatus.ARRIVED}),
}


def load_job(db: Session, job_id: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.")
    return job


def load_owned_job(db: Session, job_id: str, worker: AuthenticatedWorker) -> Job:
    job = load_job(db, job_id)
    ensure_worker_owns(worker, job.assigned_worker_id or "")
    return job


def check_path(job: Job, path: Sequence[JobStatus]) -> JobStatus:
    """409 unless the job can walk `path` one allowed step at a time.
    Returns the job's current status."""
    current = JobStatus(job.status)
    step = current
    for target in path:
        if step not in ALLOWED_FROM.get(target, frozenset()):
            raise ApiError(
                ErrorCode.CONFLICT,
                f"A job that is '{current.value}' cannot move to '{path[-1].value}'.",
                details={"current_status": current.value, "requested_status": path[-1].value},
            )
        step = target
    return current


# Instant Cycle 2, Owner decision: a job with an online payment moves towards
# a worker only once the capture is CONFIRMED (`payments.captured_at`).
# Payment-pending jobs can't reach these statuses anyway (`ALLOWED_FROM`);
# this is the single choke point that keeps it so.
PAYMENT_GATED: frozenset[JobStatus] = frozenset({
    JobStatus.VALIDATED, JobStatus.READY_FOR_DISPATCH, JobStatus.OFFERED, JobStatus.ASSIGNED, JobStatus.ACCEPTED,
})


def _require_confirmed_payment(db: Session, job: Job) -> None:
    from app.payments.models import Payment  # local: payments imports this module

    payment = db.scalar(select(Payment).where(Payment.job_id == job.id, Payment.kind == "advance")
                        .order_by(Payment.sequence).limit(1))  # T-M1b: dispatch waits for the ADVANCE
    if payment is not None and payment.captured_at is None:
        raise ApiError(ErrorCode.CONFLICT, "This booking's payment has not been confirmed.",
                       details={"reason": "payment_not_captured", "payment_status": payment.status})


def compare_and_set(
    db: Session,
    job: Job,
    *,
    expected: JobStatus,
    target: JobStatus,
    now: datetime,
    actor: JobActor,
    extra: dict[str, Any] | None = None,
    worker_id: str | None = None,
    where: Sequence[ColumnElement[bool]] = (),
    metadata: dict[str, Any] | None = None,
    conflict_message: str = "This job was changed by another request. Please refresh.",
    event_type: JobEventType | None = None,
) -> Job:
    """Single UPDATE guarded by the status the caller validated (and the
    owner, for worker moves, plus any extra `where`). A concurrent change
    makes it match nothing, which is a 409 rather than an overwrite.

    On success, appends the transition's job event (`actor`, `metadata`)
    in the same transaction; a 409 writes no event. The event type is the
    target's (`EVENT_TYPE_BY_TARGET`) unless `event_type` is given (Module
    54: a validated job's first entry into the queue is `dispatch_ready`)."""
    if target in PAYMENT_GATED:
        _require_confirmed_payment(db, job)
    conditions = [Job.id == job.id, Job.status == expected.value, *where]
    if worker_id is not None:
        conditions.append(Job.assigned_worker_id == worker_id)
    result = db.execute(
        update(Job)
        .where(*conditions)
        .values(status=target.value, updated_at=now, **(extra or {}))
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        raise ApiError(ErrorCode.CONFLICT, conflict_message)
    record_job_event(db, job_id=job.id, event_type=event_type or EVENT_TYPE_BY_TARGET[target], actor=actor,
                     now=now,
                     from_status=expected, to_status=target, metadata=metadata)
    db.refresh(job)
    return job


def transition_job(
    db: Session,
    *,
    job_id: str,
    worker: AuthenticatedWorker,
    target: JobStatus,
    now: datetime,
    validate: Callable[[Job], dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> Job:
    """Worker move: 404 unknown job · 403 not the worker's · 409 status
    doesn't allow `target` · then `validate` (may raise / return extra
    columns) · then a compare-and-set UPDATE + event (actor: the worker)."""
    job = load_owned_job(db, job_id, worker)
    current = check_path(job, [target])
    extra = validate(job) if validate else {}
    return compare_and_set(db, job, expected=current, target=target, now=now, extra=extra,
                           worker_id=worker.worker_id, actor=JobActor.worker(worker.worker_id),
                           metadata=metadata)
