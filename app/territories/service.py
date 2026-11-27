"""Territory coverage and operations-only writes (Module 30).

Coverage is derived, never stored: a worker covers a territory when they
have an ACTIVE assignment to it AND the territory itself is ACTIVE."""

from collections.abc import Sequence
from datetime import datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.territories.models import ServiceTerritory, WorkerServiceTerritory

# A job's territory can be set until it is offered to anyone.
TERRITORY_EDITABLE = frozenset({JobStatus.REQUESTED, JobStatus.VALIDATED, JobStatus.READY_FOR_DISPATCH})


def coverage_for(db: Session, worker_ids: Sequence[str], territory_id: str) -> dict[str, bool]:
    covered = set(db.scalars(
        select(WorkerServiceTerritory.worker_id)
        .join(ServiceTerritory, ServiceTerritory.id == WorkerServiceTerritory.territory_id)
        .where(WorkerServiceTerritory.worker_id.in_(worker_ids),
               WorkerServiceTerritory.territory_id == territory_id,
               WorkerServiceTerritory.active.is_(True), ServiceTerritory.active.is_(True))))
    return {worker_id: worker_id in covered for worker_id in worker_ids}


def require_territory(db: Session, territory_id: str) -> ServiceTerritory:
    territory = db.get(ServiceTerritory, territory_id)
    if territory is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Territory not found.")
    return territory


def set_territory(db: Session, territory_id: str, name: str | None, code: str | None, active: bool | None,
                  now: datetime) -> ServiceTerritory:
    """Create/update. Creating needs a name and a code (active defaults to
    true); an update changes only what is given. Codes are unique (409)."""
    if code is not None and db.scalar(select(ServiceTerritory.id).where(
            ServiceTerritory.code == code, ServiceTerritory.id != territory_id)):
        raise ApiError(ErrorCode.CONFLICT, "Another territory already uses this code.")
    territory = db.get(ServiceTerritory, territory_id)
    if territory is None:
        if name is None or code is None:
            raise ApiError(ErrorCode.VALIDATION, "A new territory needs a name and a code.")
        territory = ServiceTerritory(id=territory_id, name=name, code=code,
                                     active=True if active is None else active, created_at=now, updated_at=now)
        db.add(territory)
    else:
        if name is not None:
            territory.name = name
        if code is not None:
            territory.code = code
        if active is not None:
            territory.active = active
        territory.updated_at = now
    db.flush()
    return territory


def set_worker_territory(db: Session, worker_id: str, territory_id: str, active: bool,
                         now: datetime) -> WorkerServiceTerritory:
    """One row per worker+territory: a repeat PUT updates it in place."""
    require_territory(db, territory_id)
    row = db.scalar(select(WorkerServiceTerritory).where(
        WorkerServiceTerritory.worker_id == worker_id, WorkerServiceTerritory.territory_id == territory_id))
    if row is None:
        row = WorkerServiceTerritory(id=f"wterr-{uuid4().hex}", worker_id=worker_id, territory_id=territory_id,
                                     active=active, created_at=now, updated_at=now)
        db.add(row)
    else:
        row.active, row.updated_at = active, now
    db.flush()
    return row


def set_job_territory(db: Session, job: Job, territory_id: str | None, now: datetime) -> Job:
    """Sets/clears the job's territory while it is unassigned and not yet
    offered (409 otherwise). Not a status change, so no job event."""
    if territory_id is not None:
        require_territory(db, territory_id)
    if job.assigned_worker_id is not None or JobStatus(job.status) not in TERRITORY_EDITABLE:
        raise ApiError(ErrorCode.CONFLICT, "The territory can only change before the job is offered.",
                       details={"current_status": job.status})
    job.territory_id, job.updated_at = territory_id, now
    db.flush()
    return job


def worker_territories(db: Session, worker_id: str) -> list[tuple[WorkerServiceTerritory, ServiceTerritory]]:
    rows = db.execute(
        select(WorkerServiceTerritory, ServiceTerritory)
        .join(ServiceTerritory, ServiceTerritory.id == WorkerServiceTerritory.territory_id)
        .where(WorkerServiceTerritory.worker_id == worker_id).order_by(ServiceTerritory.code))
    return [(row, territory) for row, territory in rows.tuples()]
