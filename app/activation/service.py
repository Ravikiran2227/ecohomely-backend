"""Instant Cycle 4: Ops-controlled worker activation (contract §3.3).

- Readiness (`missing`) is INFORMATIONAL: dispatch already excludes a worker
  without territory / skill / qualification / capacity / schedule; what an
  operator must check before activating is an Owner policy, not invented here.
- Deactivation needs a reason and is refused while the worker holds an open
  job (assigned … evidence_submitted): Operations reassign first. Pending
  offers are left to expire — an inactive worker cannot accept them.
- Every change is an append-only `worker_status_events` row."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.activation.models import StatusEventType, WorkerStatusEvent
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.workers.models import Worker

OPEN_JOB_STATUSES = (JobStatus.ASSIGNED, JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED,
                     JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED,
                     JobStatus.EVIDENCE_SUBMITTED)
READINESS = ("territory", "skill", "qualification", "capacity", "schedule")


@dataclass(frozen=True)
class Activation:
    worker: Worker
    missing: list[str]
    open_job_ids: list[str]
    events: list[WorkerStatusEvent]

    @property
    def dispatch_ready(self) -> bool:
        return self.worker.active and not self.missing


def load_worker(db: Session, worker_id: str, *, lock: bool = False) -> Worker:
    query = select(Worker).where(Worker.id == worker_id)
    worker = db.scalar(query.with_for_update() if lock else query)
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    return worker


def missing_setup(db: Session, worker_id: str) -> list[str]:
    from app.availability.models import WorkerCapacity
    from app.eligibility.models import SkillStatus, WorkerQualification, WorkerSkill
    from app.schedule.models import WorkerScheduleEntry
    from app.territories.models import WorkerServiceTerritory

    def count(model: type, *conditions: object) -> int:
        return db.scalar(select(func.count()).select_from(model).where(model.worker_id == worker_id, *conditions)) or 0

    present = {
        "territory": count(WorkerServiceTerritory, WorkerServiceTerritory.active.is_(True)),
        "skill": count(WorkerSkill, WorkerSkill.status == SkillStatus.ACTIVE.value),
        "qualification": count(WorkerQualification, WorkerQualification.status == "approved"),
        "capacity": count(WorkerCapacity, WorkerCapacity.max_capacity > 0),
        "schedule": count(WorkerScheduleEntry),
    }
    return [name for name in READINESS if not present[name]]


def open_jobs(db: Session, worker_id: str) -> list[str]:
    return list(db.scalars(select(Job.id).where(Job.assigned_worker_id == worker_id,
                                                Job.status.in_([s.value for s in OPEN_JOB_STATUSES]))
                           .order_by(Job.scheduled_at, Job.id)))


def events(db: Session, worker_id: str) -> list[WorkerStatusEvent]:
    return list(db.scalars(select(WorkerStatusEvent).where(WorkerStatusEvent.worker_id == worker_id)
                           .order_by(WorkerStatusEvent.id)))


def view(db: Session, worker_id: str) -> Activation:
    worker = load_worker(db, worker_id)
    return Activation(worker=worker, missing=missing_setup(db, worker_id), open_job_ids=open_jobs(db, worker_id),
                      events=events(db, worker_id))


def record(db: Session, worker_id: str, event_type: StatusEventType, *, actor_id: str, reason: str | None,
           now: datetime) -> None:
    db.add(WorkerStatusEvent(worker_id=worker_id, event_type=event_type.value, reason=reason, actor_id=actor_id,
                             created_at=now))
    db.flush()


def set_active(db: Session, worker_id: str, active: bool, *, actor_id: str, reason: str | None,
               now: datetime) -> Activation:
    reason = (reason or "").strip() or None
    if not active and reason is None:
        raise ApiError(ErrorCode.VALIDATION, "A reason is required to deactivate a worker.",
                       details={"reason": "reason_required"})
    worker = load_worker(db, worker_id, lock=True)
    if worker.active == active:
        return view(db, worker_id)  # idempotent: no new event
    if not active:
        holding = open_jobs(db, worker_id)
        if holding:
            raise ApiError(ErrorCode.CONFLICT, "Reassign this worker's open jobs before deactivating.",
                           details={"reason": "worker_has_open_jobs", "job_ids": holding})
    worker.active = active
    record(db, worker_id, StatusEventType.ACTIVATED if active else StatusEventType.DEACTIVATED, actor_id=actor_id,
           reason=reason, now=now)
    return view(db, worker_id)
