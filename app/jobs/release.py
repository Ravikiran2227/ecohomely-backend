"""Explicit release of a pre-assigned job (Modules 42/43): the ONE way a
worker's pre-assignment is removed.

Pre-assigned = the job names the worker and is still awaiting their
acceptance (`ALLOWED_FROM[ACCEPTED]`: ASSIGNED or OFFERED). Released =
`assigned_worker_id` cleared and the job back in READY_FOR_DISPATCH, the
existing dispatchable state — offered to nobody. Nothing here dispatches,
selects a worker or creates an offer; anything past acceptance is never
released.

The worker's own offer for the job (Module 22), if still PENDING, is
closed first through the existing paths — never deleted or fabricated:

- live  -> `record_rejection` (`offer_rejected`, rejection reason = the
           caller's cause); the reopen reason is `offer_rejected`;
- due   -> the existing lazy expiry (`expire_due_offers_for_job`, no
           event of its own); reopen reason `assignment_released`;
- none / already closed -> nothing to close; reopen reason
           `assignment_released`.

Then one guarded compare-and-set (current status -> READY_FOR_DISPATCH,
only while still assigned to this worker and with no pending offer) that
records the existing status-change event for READY_FOR_DISPATCH,
`dispatch_reopened` (system actor; metadata `offer_id` when an offer was
closed, `worker_id`, `reason`, `unassigned_worker_id`, `requested_by`).
Any failure is a 409 and the request rolls back: never a partial release.

The caller decides WHY a release is allowed (`cause`): it validates the
job and returns the reason, or raises. The schedule-impact action
(`app/schedule/actions.py`) is the only caller — there is no generic
release endpoint."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM
from app.jobs.models import Job
from app.jobs.transitions import ALLOWED_FROM, compare_and_set, load_job
from app.offers.models import JobOffer, OfferStatus
from app.offers.service import OFFER_REJECTED, expire_due_offers_for_job, record_rejection

# `dispatch_reopened` reason when no live offer was rejected (Module 43).
ASSIGNMENT_RELEASED = "assignment_released"

# Pre-assigned statuses a release starts from: those still awaiting acceptance.
RELEASABLE = ALLOWED_FROM[JobStatus.ACCEPTED]


@dataclass(frozen=True)
class Release:
    job: Job
    from_status: JobStatus
    # The worker's offer this release closed (now rejected / expired), if any.
    closed_offer: JobOffer | None
    cause: str


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # naive values (SQLite) are UTC


def release_preassigned_assignment(db: Session, job_id: str, worker_id: str, now: datetime, *,
                                   requested_by: str, cause: Callable[[Job], str]) -> Release:
    """404 unknown job; 409 (nothing written) when the job is dispatched
    work, not this worker's, past acceptance, or has an offer state no
    release can start from; then `cause(job)` (may raise); then the
    writes."""
    job = load_job(db, job_id)
    current = JobStatus(job.status)
    if job.assigned_worker_id is None and current in RELEASABLE:
        raise ApiError(ErrorCode.CONFLICT, "Dispatched work is not pre-assigned; use reject_offer.",
                       details={"work_type": "dispatched", "current_status": job.status})
    if job.assigned_worker_id != worker_id or current not in RELEASABLE:
        raise ApiError(ErrorCode.CONFLICT, "This job is no longer awaiting this worker's acceptance.",
                       details={"current_status": job.status})

    pending = db.scalar(select(JobOffer).where(JobOffer.job_id == job.id,
                                               JobOffer.status == OfferStatus.PENDING.value))
    if pending is not None and pending.worker_id != worker_id:
        raise ApiError(ErrorCode.CONFLICT, "Another worker has a pending offer for this job.",
                       details={"work_type": "pre_assigned", "current_status": job.status})
    accepted = db.scalar(select(JobOffer.id).where(JobOffer.job_id == job.id,
                                                   JobOffer.status == OfferStatus.ACCEPTED.value))
    if accepted is not None:  # not reachable through the lifecycle; never released over
        raise ApiError(ErrorCode.CONFLICT, "This job has an accepted offer.",
                       details={"work_type": "pre_assigned", "current_status": job.status,
                                "offer_status": OfferStatus.ACCEPTED.value})

    reason = cause(job)

    reopen_reason = ASSIGNMENT_RELEASED
    if pending is not None and _aware(pending.expires_at) > now:
        record_rejection(db, pending, reason, SYSTEM, now, metadata={"requested_by": requested_by})
        reopen_reason = OFFER_REJECTED
    elif pending is not None:
        expire_due_offers_for_job(db, job.id, now)

    no_pending = ~exists().where(JobOffer.job_id == Job.id, JobOffer.status == OfferStatus.PENDING.value)
    compare_and_set(
        db, job, expected=current, target=JobStatus.READY_FOR_DISPATCH, now=now, actor=SYSTEM,
        extra={"assigned_worker_id": None}, worker_id=worker_id, where=[no_pending],
        metadata={**({"offer_id": pending.id} if pending is not None else {}), "worker_id": worker_id,
                  "reason": reopen_reason, "unassigned_worker_id": worker_id, "requested_by": requested_by},
        conflict_message="This job was changed by another request.",
    )
    if pending is not None:
        db.refresh(pending)
    return Release(job=job, from_status=current, closed_offer=pending, cause=reason)
