"""Operations actions on schedule impact (Module 41).

The schedule-impact report (Module 40) stays read only; nothing here runs
because of it. Operations explicitly request ONE supported action, which is
re-validated against current state and executed through the existing
authoritative write.

Supported: `reject_offer` — a worker's live PENDING offer for a DISPATCHED
job (unassigned, OFFERED), only while the worker's CURRENT schedule does
not cover the job. Executed by `app/offers/service.record_rejection`, the
same guarded PENDING -> REJECTED + `offer_rejected` event +
`reopen_for_dispatch` as the worker's own rejection. The job goes back to
READY_FOR_DISPATCH; it is NOT offered to anyone (dispatch stays an
explicit, separate operations call).

Audit: the existing actor model has no operations actor; as for dispatch
(Module 25), the event's actor is `system` and `requested_by` names the
operator. `rejection_reason` is the current exclusion reason
(`scheduled_off` / `schedule_insufficient`).

`reject_offer` still refuses pre-assigned work: rejecting its offer alone
leaves the job assigned and acceptable (Module 22).

`unassign_worker` (Modules 42/43) releases pre-assigned work — see
`unassign_uncovered_preassigned` and `app/jobs/release.py`.

A refused action writes nothing — including no lazy expiry: an offer past
`expires_at` is refused as expired and left for the existing paths."""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.dispatch.service import ExclusionReason
from app.jobs.events import SYSTEM
from app.jobs.models import Job
from app.jobs.release import Release, release_preassigned_assignment
from app.jobs.transitions import load_job
from app.offers.models import JobOffer
from app.offers.service import (
    assigned_work_refusal,
    aware,
    live_offer_refusal,
    offered_job_refusal,
    record_rejection,
    schedule_exclusion,
)


class ScheduleImpactAction(StrEnum):
    REJECT_OFFER = "reject_offer"
    UNASSIGN_WORKER = "unassign_worker"  # Module 42


def reject_uncovered_offer(db: Session, worker_id: str, job_id: str, operator_id: str,
                           now: datetime) -> tuple[Job, JobOffer, ExclusionReason]:
    """Re-checks everything against current rows, then rejects. 404 unknown
    job / no offer for this worker; 409 (nothing written) when the work is
    pre-assigned, no longer this worker's pending dispatched offer, or now
    covered by the schedule."""
    job = load_job(db, job_id)
    # The shared operations-rejection refusals (extracted unchanged in Module 51).
    refusal = assigned_work_refusal(job.status, job.assigned_worker_id, worker_id)
    if refusal is not None:
        raise refusal

    offer = db.scalar(select(JobOffer).where(JobOffer.job_id == job.id, JobOffer.worker_id == worker_id)
                      .order_by(JobOffer.offered_at.desc(), JobOffer.id.desc()).limit(1))
    if offer is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Offer not found.")
    refusal = live_offer_refusal(offer.status, aware(offer.expires_at) <= now) or offered_job_refusal(job.status)
    if refusal is not None:
        raise refusal

    reason = schedule_exclusion(db, job, worker_id)
    if reason is None:
        raise ApiError(ErrorCode.CONFLICT, "The worker's current schedule covers this job.",
                       details={"schedule_coverage": "covered"})

    record_rejection(db, offer, reason.value, SYSTEM, now, metadata={"requested_by": operator_id})
    db.refresh(job)
    return job, offer, reason


def unassign_uncovered_preassigned(db: Session, worker_id: str, job_id: str, operator_id: str,
                                   now: datetime) -> tuple[Release, ExclusionReason]:
    """`unassign_worker` (Modules 42/43): releases a pre-assigned job the
    worker's CURRENT schedule no longer covers, through the one release
    operation (`app/jobs/release.py`: ASSIGNED or OFFERED ->
    READY_FOR_DISPATCH, assignment cleared, the worker's pending offer
    closed through the existing rejection/expiry, offered to nobody).

    The schedule is the release's cause: re-evaluated here after the state
    checks, 409 `covered` (nothing written) when it covers the job again."""
    exclusion: list[ExclusionReason] = []

    def schedule_conflict(job: Job) -> str:
        reason = schedule_exclusion(db, job, worker_id)
        if reason is None:
            raise ApiError(ErrorCode.CONFLICT, "The worker's current schedule covers this job.",
                           details={"schedule_coverage": "covered"})
        exclusion.append(reason)
        return reason.value

    release = release_preassigned_assignment(db, job_id, worker_id, now, requested_by=operator_id,
                                             cause=schedule_conflict)
    return release, exclusion[0]
