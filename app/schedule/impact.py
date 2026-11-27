"""Schedule impact on pending work (Module 40) — READ ONLY.

"Which of this worker's pending work does the worker's CURRENT schedule
no longer cover?" Computed on request from authoritative current rows;
nothing is stored, cached or snapshotted, and nothing is written: no job,
offer, assignment, schedule, availability, capacity or event changes.
Acceptance (Modules 38/39) stays the final authority.

Pending work = work the worker can still accept, exactly what the two
acceptance paths would consider:

- pre-assigned: a job assigned to the worker whose status may still move
  to ACCEPTED (`ALLOWED_FROM[ACCEPTED]`: ASSIGNED or OFFERED) — the direct
  `POST /worker/jobs/{id}/accept` route;
- dispatched: the worker's live PENDING offer (`expires_at` after `now`)
  whose job is unassigned and in one of those statuses — what
  `accept_offer` would accept.

One item per job. A live pending offer for a job pre-assigned to the same
worker (Module 22) is the same acceptance decision: it is reported once,
as pre-assigned, with the offer's id. An offer whose job is assigned to a
different worker cannot be accepted and is not pending work.

Expiry: offers past `expires_at` are left out as if expired, by a filter
only. The lazy expiry write (`expire_due_offers`) is NOT called, so this
report never expires an offer or reopens a job; the existing read/act
paths still do that as before.

Coverage reuses `app/offers/service.schedule_exclusion` (the same window
and reason rule as acceptance, on Module 37's `window_coverage`)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.jobs.transitions import ALLOWED_FROM
from app.offers.models import JobOffer, OfferStatus
from app.offers.service import schedule_exclusion

# Statuses a job can be accepted from — the existing lifecycle, not a new state.
_ACCEPTABLE = sorted(s.value for s in ALLOWED_FROM[JobStatus.ACCEPTED])


class WorkType(StrEnum):
    PRE_ASSIGNED = "pre_assigned"
    DISPATCHED = "dispatched"


class ScheduleCoverage(StrEnum):
    """`covered`, or the existing dispatch/acceptance exclusion reason."""

    COVERED = "covered"
    SCHEDULED_OFF = "scheduled_off"
    SCHEDULE_INSUFFICIENT = "schedule_insufficient"


@dataclass(frozen=True)
class PendingWorkImpact:
    work_type: WorkType
    job: Job
    offer: JobOffer | None
    coverage: ScheduleCoverage


def pending_work_impact(db: Session, worker_id: str, now: datetime) -> list[PendingWorkImpact]:
    """The worker's pending work with its current schedule coverage, by
    `scheduled_at` then job id. Reads only."""
    live_offers = list(db.scalars(
        select(JobOffer).join(Job, Job.id == JobOffer.job_id).where(
            JobOffer.worker_id == worker_id, JobOffer.status == OfferStatus.PENDING.value,
            JobOffer.expires_at > now, Job.status.in_(_ACCEPTABLE),
            or_(Job.assigned_worker_id.is_(None), Job.assigned_worker_id == worker_id))))
    offer_by_job = {o.job_id: o for o in live_offers}  # at most one pending offer per job
    jobs = list(db.scalars(select(Job).where(
        Job.status.in_(_ACCEPTABLE),
        or_(Job.assigned_worker_id == worker_id, Job.id.in_(list(offer_by_job))))
        .order_by(Job.scheduled_at, Job.id)))

    items = []
    for job in jobs:
        work_type = WorkType.PRE_ASSIGNED if job.assigned_worker_id == worker_id else WorkType.DISPATCHED
        reason = schedule_exclusion(db, job, worker_id)
        coverage = ScheduleCoverage(reason.value) if reason is not None else ScheduleCoverage.COVERED
        items.append(PendingWorkImpact(work_type, job, offer_by_job.get(job.id), coverage))
    return items
