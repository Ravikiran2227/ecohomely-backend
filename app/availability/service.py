"""Availability and capacity, evaluated separately (never folded into
eligibility or into one "can dispatch" flag).

Missing records are NOT defaulted (Module 26): a worker who has never set
availability, or has no capacity record, reads as "not set" and is not
dispatchable. Availability is set by the worker; max capacity only by
operations.

Current workload is derived, never stored: the distinct jobs the worker is
committed to or has been offered — jobs assigned to them that are not yet
finished on their side (`OPEN_JOB_STATUSES`) plus jobs with a live PENDING
offer to them. Each job counts once.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.availability.models import AvailabilityStatus, WorkerAvailability, WorkerCapacity
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.offers.models import JobOffer, OfferStatus
from app.workers.lock import lock_worker

# Operations-set ceiling for max_capacity (the app's model only requires >= 1).
MAX_CAPACITY_LIMIT = 20

# Assigned and still in the worker's hands. From EVIDENCE_SUBMITTED on, the
# remaining steps belong to the customer / quality review.
OPEN_JOB_STATUSES: frozenset[JobStatus] = frozenset({
    JobStatus.OFFERED, JobStatus.ASSIGNED, JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED,
    JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED,
})


@dataclass(frozen=True)
class AvailabilityResult:
    status: AvailabilityStatus | None  # None: never set
    is_available: bool

    @property
    def is_set(self) -> bool:
        return self.status is not None


@dataclass(frozen=True)
class CapacityResult:
    max_capacity: int | None  # None: no capacity record
    current_workload: int
    has_capacity: bool

    @property
    def is_set(self) -> bool:
        return self.max_capacity is not None


def availability_for(db: Session, worker_ids: Sequence[str]) -> dict[str, AvailabilityResult]:
    stored = {
        row.worker_id: AvailabilityStatus(row.status)
        for row in db.scalars(select(WorkerAvailability).where(WorkerAvailability.worker_id.in_(worker_ids)))
    }
    result = {}
    for worker_id in worker_ids:
        status = stored.get(worker_id)
        result[worker_id] = AvailabilityResult(status=status, is_available=status == AvailabilityStatus.AVAILABLE)
    return result


def workload_for(db: Session, worker_ids: Sequence[str], now: datetime) -> dict[str, int]:
    jobs: dict[str, set[str]] = {worker_id: set() for worker_id in worker_ids}
    for worker_id, job_id in db.execute(
        select(Job.assigned_worker_id, Job.id).where(
            Job.assigned_worker_id.in_(worker_ids), Job.status.in_([s.value for s in OPEN_JOB_STATUSES])
        )
    ):
        jobs[worker_id].add(job_id)
    for worker_id, job_id in db.execute(
        select(JobOffer.worker_id, JobOffer.job_id).where(
            JobOffer.worker_id.in_(worker_ids),
            JobOffer.status == OfferStatus.PENDING.value,
            JobOffer.expires_at > now,
        )
    ):
        jobs[worker_id].add(job_id)
    return {worker_id: len(ids) for worker_id, ids in jobs.items()}


def capacity_for(db: Session, worker_ids: Sequence[str], now: datetime) -> dict[str, CapacityResult]:
    maxima = {
        row.worker_id: row.max_capacity
        for row in db.scalars(select(WorkerCapacity).where(WorkerCapacity.worker_id.in_(worker_ids)))
    }
    workload = workload_for(db, worker_ids, now)
    result = {}
    for worker_id in worker_ids:
        maximum = maxima.get(worker_id)
        result[worker_id] = CapacityResult(
            max_capacity=maximum, current_workload=workload[worker_id],
            has_capacity=maximum is not None and workload[worker_id] < maximum,
        )
    return result


def set_availability(
    db: Session, worker_id: str, status: AvailabilityStatus, reason: str | None, now: datetime
) -> WorkerAvailability:
    """Upsert of the worker's own current availability, stamped with the
    server clock. A concurrent first write is retried as an update.

    Module 45: takes the worker-row lock first, so it serialises with the
    final readiness check of a dispatch to this worker."""
    lock_worker(db, worker_id)
    row = db.get(WorkerAvailability, worker_id, populate_existing=True)
    if row is None:
        try:
            with db.begin_nested():
                row = WorkerAvailability(worker_id=worker_id, status=status.value, reason=reason,
                                         created_at=now, updated_at=now)
                db.add(row)
            return row
        except IntegrityError:
            row = db.get(WorkerAvailability, worker_id)
            assert row is not None
    row.status, row.reason, row.updated_at = status.value, reason, now
    db.flush()
    return row


def set_max_capacity(db: Session, worker_id: str, max_capacity: int, now: datetime) -> WorkerCapacity:
    """Operations only. Never touches workload (always derived), and never
    revokes work: lowering it below the current workload only limits new
    offers (Module 26).

    Module 45: takes the worker-row lock first, so it serialises with the
    final capacity check of a dispatch to this worker."""
    lock_worker(db, worker_id)
    row = db.get(WorkerCapacity, worker_id, populate_existing=True)
    if row is None:
        row = WorkerCapacity(worker_id=worker_id, max_capacity=max_capacity, created_at=now, updated_at=now)
        db.add(row)
    else:
        row.max_capacity, row.updated_at = max_capacity, now
    db.flush()
    return row
