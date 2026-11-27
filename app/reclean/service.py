"""Phase 2.4C: Operations create a linked follow-up re-clean job.

    original (RE_CLEAN_REQUIRED, issue OPEN) ──(Operations: create)──►
        follow-up  `requested` → `validated` → `dispatch_ready`   (READY_FOR_DISPATCH, unassigned)
        issue      OPEN → IN_PROGRESS
        original   `re_clean_created`                            (status unchanged)

One transaction (U1): the original job's row is locked (`FOR UPDATE`), the
original, its quality issue and the copied service definition are checked,
the issue moves OPEN -> IN_PROGRESS by compare-and-set, then the follow-up is
inserted and walks the EXISTING customer-job steps into the Dispatch Queue
(`app/customers/service.queue_validated_job`) and the original records its event.
Any failure raises and the request's transaction rolls everything back.

Never dispatched here (D11, D12): the follow-up waits in the existing
Dispatch Queue for an explicit Operations dispatch, which applies every
existing eligibility, availability, capacity, schedule and territory rule —
the original worker included, on equal terms (D13). The original job keeps
its RE_CLEAN_REQUIRED status and history (D16).

Copied (U3): the customer, the service and category, the package fields
and so the checklist template, the address, area, coordinates, territory,
instructions and duration. Never copied: worker, offers, arrival, checklist,
evidence, confirmation, review or anything earnings-related — the follow-up
has its own visit, evidence, customer confirmation and quality review (D14).
The package version is the one the original was booked with (not the
current one) and must still exist with its checklist and duration
unchanged: a service definition is never silently changed.

Scheduling (U2): the customer booking lead time does not apply; the time
must not be in the past and the existing booking horizon and same-local-date
window rules apply. Validation otherwise reuses the customer-job checks
(customer active, service known, territory set and active).

Idempotency: one follow-up per issue, ever (`uq_jobs_re_clean_issue_id`). A
retry of the same request returns the existing follow-up (200); a different
request for the same issue is 409 `re_clean_exists`. A concurrent duplicate
loses on the unique index and is answered the same way."""

from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import uuid4

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.customers.service import _check_schedule, fingerprint, queue_validated_job, validation_failures
from app.eligibility.service import service_id_for
from app.jobs.checklist_catalog import package_template
from app.jobs.completion_models import QualityIssue
from app.jobs.enums import JobPriority, JobStatus, QualityIssueStatus
from app.jobs.events import SYSTEM, JobEventType, record_job_event
from app.jobs.models import Job
from app.packages.catalog import duration_minutes, find_version


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


class ReCleanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The original job's quality issue this re-clean answers.
    issue_id: Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_non_blank)]
    # When Operations scheduled the visit (U2, U11).
    scheduled_at: AwareDatetime
    # Defaults to the original job's priority.
    priority: JobPriority | None = None


def _conflict(message: str, reason: str, **details: object) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason, **details})


def _follow_up_for(db: Session, issue_id: str) -> Job | None:
    return db.scalar(select(Job).where(Job.re_clean_issue_id == issue_id))


def _replay(existing: Job, request_fingerprint: str) -> tuple[Job, bool]:
    if existing.request_fingerprint != request_fingerprint:
        raise _conflict("A re-clean already exists for this quality issue.", "re_clean_exists",
                        follow_up_job_id=existing.id)
    return existing, False


def service_definition_problems(job: Job) -> list[str]:
    """Whether the original's package definition can be re-used unchanged:
    the exact booked version still exists for the job's service, with its
    checklist template, a quantity it allows and the same duration."""
    if job.package_id is None:
        return []  # a category job: its checklist is the category's template
    version = find_version(job.package_id, job.package_version or 0)
    if version is None or version.service_id != service_id_for(job.service_category):
        return ["package_unknown"]
    if package_template(version.checklist_template) is None:
        return ["checklist_unknown"]
    if not 1 <= (job.quantity or 0) <= version.maximum_quantity:
        return ["quantity_out_of_range"]
    if duration_minutes(version, job.quantity or 1) != job.estimated_duration_minutes:
        return ["duration_mismatch"]
    return []


def create_re_clean(db: Session, original_id: str, body: ReCleanRequest, operator_id: str,
                    now: datetime) -> tuple[Job, bool]:
    """Returns (follow-up, created). 404 unknown job / issue not on it; 409
    with `details.reason`: `re_clean_exists`, `not_re_clean_required`,
    `issue_not_open`, `customer_required` (D21), `service_definition_invalid`,
    `validation_failures`; 422 schedule. Nothing is written on any refusal."""
    scheduled_at = body.scheduled_at.astimezone(UTC)
    request_fingerprint = fingerprint({"issue_id": body.issue_id, "scheduled_at": scheduled_at.isoformat(),
                                       "priority": body.priority.value if body.priority else None})

    original = db.scalar(select(Job).where(Job.id == original_id).with_for_update(of=Job)
                         .execution_options(populate_existing=True))
    if original is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.")
    issue = db.scalar(select(QualityIssue).where(QualityIssue.id == body.issue_id).with_for_update()
                      .execution_options(populate_existing=True))
    if issue is None or issue.job_id != original.id:
        raise ApiError(ErrorCode.NOT_FOUND, "This job has no such quality issue.")

    existing = _follow_up_for(db, issue.id)
    if existing is not None:
        return _replay(existing, request_fingerprint)
    if original.status != JobStatus.RE_CLEAN_REQUIRED.value:
        raise _conflict("Only a job that failed quality review can be re-cleaned.", "not_re_clean_required",
                        current_status=original.status)
    if issue.status != QualityIssueStatus.OPEN.value:
        raise _conflict("This quality issue is not open.", "issue_not_open", issue_status=issue.status)
    if original.customer_id is None:
        raise _conflict("A job without a customer cannot have a customer-facing re-clean.", "customer_required")
    problems = service_definition_problems(original)
    if problems:
        raise _conflict("The original service definition can no longer be used unchanged.",
                        "service_definition_invalid", problems=problems)
    _check_schedule(scheduled_at, original.estimated_duration_minutes, now, min_lead=timedelta(0))

    follow_up = Job(
        id=f"job-{uuid4().hex}", customer_id=original.customer_id, idempotency_key=None,
        request_fingerprint=request_fingerprint, customer_name=original.customer_name,
        service_category=original.service_category, package_name=original.package_name,
        instructions=original.instructions, address=original.address, area=original.area,
        latitude=original.latitude, longitude=original.longitude, scheduled_at=scheduled_at,
        estimated_duration_minutes=original.estimated_duration_minutes,
        priority=(body.priority.value if body.priority else original.priority),
        status=JobStatus.REQUESTED.value, assigned_worker_id=None, territory_id=original.territory_id,
        package_id=original.package_id, package_version=original.package_version, quantity=original.quantity,
        re_clean_of_job_id=original.id, re_clean_issue_id=issue.id, created_at=now, updated_at=now,
    )
    failures = validation_failures(db, follow_up, now, min_lead=timedelta(0))
    if failures:
        raise ApiError(ErrorCode.CONFLICT, "This re-clean cannot be validated.",
                       details={"reason": "validation_failures", "validation_failures": failures})

    # The issue's compare-and-set comes first: it is the guard against a
    # concurrent create (whoever moves the issue out of OPEN creates the
    # follow-up), and as the transaction's first write it also makes the
    # savepoint below a true nested one on every database.
    moved = db.execute(
        update(QualityIssue)
        .where(QualityIssue.id == issue.id, QualityIssue.status == QualityIssueStatus.OPEN.value)
        .values(status=QualityIssueStatus.IN_PROGRESS.value, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        winner = _follow_up_for(db, issue.id)
        if winner is not None:  # a concurrent create won: answered like a retry (or 409)
            return _replay(winner, request_fingerprint)
        raise _conflict("This quality issue was changed by another request.", "issue_not_open")
    try:
        with db.begin_nested():  # last line of defence: the unique index
            db.add(follow_up)
            db.flush()
            record_job_event(db, job_id=follow_up.id, event_type=JobEventType.REQUESTED, actor=SYSTEM, now=now,
                             to_status=JobStatus.REQUESTED,
                             metadata={"requested_by": operator_id, "re_clean_of_job_id": original.id,
                                       "issue_id": issue.id})
    except IntegrityError:
        winner = _follow_up_for(db, issue.id)
        if winner is None:  # not the duplicate: a genuine integrity failure
            raise
        return _replay(winner, request_fingerprint)

    queue_validated_job(db, follow_up, operator_id, now)
    record_job_event(db, job_id=original.id, event_type=JobEventType.RE_CLEAN_CREATED, actor=SYSTEM, now=now,
                     metadata={"follow_up_job_id": follow_up.id, "issue_id": issue.id, "requested_by": operator_id})
    db.flush()
    db.refresh(follow_up)
    return follow_up, True


def unresolved_issue_counts(db: Session) -> dict[str, int]:
    """D24: quality issues still awaiting an outcome, by status."""
    counts = {status: 0 for status in (QualityIssueStatus.OPEN.value, QualityIssueStatus.IN_PROGRESS.value)}
    rows = db.execute(select(QualityIssue.status, func.count()).where(QualityIssue.status.in_(list(counts)))
                      .group_by(QualityIssue.status)).all()
    counts.update({status: count for status, count in rows})
    return counts
