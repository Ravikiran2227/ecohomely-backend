"""Availability & capacity (Module 26).

Worker routes act only on the session worker (there is no worker id in the
path or body). Availability is the worker's to set; capacity is read-only
to them — max capacity is set by operations (dev-only route below) and the
workload is always derived.
"""

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.availability.models import AvailabilityStatus, WorkerAvailability, WorkerCapacity
from app.availability.service import MAX_CAPACITY_LIMIT, capacity_for, set_availability, set_max_capacity
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/worker", tags=["availability"])
dev_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class AvailabilityUpdate(BaseModel):
    """The worker's own status. No worker id, no scheduling window."""

    model_config = ConfigDict(extra="forbid")

    status: AvailabilityStatus
    reason: str | None = Field(default=None, max_length=500)


class AvailabilityResponse(BaseModel):
    worker_id: str
    workforce_type: WorkforceType
    # null: never set — the worker is not dispatchable until they set it.
    status: AvailabilityStatus | None
    reason: str | None
    updated_at: datetime | None
    as_of: datetime

    @field_serializer("updated_at", "as_of")
    def _times(self, value: datetime | None) -> str | None:
        return _utc(value)

    @classmethod
    def of(cls, worker: Worker, row: WorkerAvailability | None, now: datetime) -> "AvailabilityResponse":
        return cls(
            worker_id=worker.id, workforce_type=WorkforceType(worker.workforce_type),
            status=AvailabilityStatus(row.status) if row else None, reason=row.reason if row else None,
            updated_at=row.updated_at if row else None, as_of=now,
        )


class CapacityResponse(BaseModel):
    worker_id: str
    workforce_type: WorkforceType
    # null: not configured by operations — the worker is not dispatchable.
    max_capacity: int | None
    # Derived from open jobs + live pending offers; never stored.
    current_workload: int
    has_capacity: bool
    updated_at: datetime | None  # when max_capacity was last set
    as_of: datetime  # when the workload was derived

    @field_serializer("updated_at", "as_of")
    def _times(self, value: datetime | None) -> str | None:
        return _utc(value)


def _capacity(db: DbSession, worker: Worker, now: datetime) -> CapacityResponse:
    result = capacity_for(db, [worker.id], now)[worker.id]
    row = db.get(WorkerCapacity, worker.id)
    return CapacityResponse(
        worker_id=worker.id, workforce_type=WorkforceType(worker.workforce_type),
        max_capacity=result.max_capacity, current_workload=result.current_workload,
        has_capacity=result.has_capacity, updated_at=row.updated_at if row else None, as_of=now,
    )


@router.get("/availability", response_model=AvailabilityResponse)
def get_my_availability(worker: CurrentWorkerRecord, db: DbSession, now: Now) -> AvailabilityResponse:
    return AvailabilityResponse.of(worker, db.get(WorkerAvailability, worker.id), now)


@router.put("/availability", response_model=AvailabilityResponse)
def set_my_availability(body: AvailabilityUpdate, worker: CurrentWorkerRecord, db: DbSession,
                        now: Now) -> AvailabilityResponse:
    reason = body.reason.strip() or None if body.reason else None
    row = set_availability(db, worker.id, body.status, reason, now)
    return AvailabilityResponse.of(worker, row, now)


@router.get("/capacity", response_model=CapacityResponse)
def get_my_capacity(worker: CurrentWorkerRecord, db: DbSession, now: Now) -> CapacityResponse:
    return _capacity(db, worker, now)


class MaxCapacityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_capacity: int = Field(ge=1, le=MAX_CAPACITY_LIMIT)


@dev_router.put("/workers/{worker_id}/capacity", response_model=CapacityResponse)
def set_worker_max_capacity(worker_id: str, body: MaxCapacityUpdate, _: OperationsActor, db: DbSession,
                            now: Now) -> CapacityResponse:
    """DEV/OPERATIONS ONLY: sets max capacity. Workload stays derived."""
    worker = db.get(Worker, worker_id)
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    set_max_capacity(db, worker.id, body.max_capacity, now)
    return _capacity(db, worker, now)
