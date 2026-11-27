"""Worker work schedule (Module 34).

The worker route is read-only and acts only on the session worker (no
worker id in the path): workers read their own active schedule and can
never change it. The schedule is managed by operations through the
dev-only routes below (mounted only with dev auth, `dev-operations:<id>`
tokens; everyone else gets 403). Schedule changes are not job events and
write none.

Exceptions (Module 35): date-specific overrides (day_off /
working_override), read by the worker for themselves and managed by
operations, under `.../schedule/exceptions`."""

from datetime import UTC, date, datetime, time
from typing import Annotated

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.jobs.events import JobEventType
from app.offers.models import JobOffer
from app.offers.schemas import OfferResponse
from app.schedule.actions import ScheduleImpactAction, reject_uncovered_offer, unassign_uncovered_preassigned
from app.schedule.impact import PendingWorkImpact, ScheduleCoverage, WorkType, pending_work_impact
from app.schedule.models import (
    DayOfWeek,
    ScheduleExceptionType,
    WorkerScheduleEntry,
    WorkerScheduleException,
    WorkerScheduleExceptionBlock,
)
from app.schedule.service import (
    ScheduleBlock,
    blocks_of,
    exceptions_for,
    put_exception,
    remove_exception,
    replace_schedule,
    schedule_for,
)
from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/worker", tags=["schedule"])
dev_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])

# Minute precision, 00:00-23:59 local wall-clock time.
_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


def _hhmm(value: time) -> str:
    return value.strftime("%H:%M")


def _parse(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


class ScheduleEntryResponse(BaseModel):
    id: str
    day_of_week: DayOfWeek
    start_time: str  # "HH:MM", local wall-clock time
    end_time: str
    active: bool
    updated_at: datetime

    @field_serializer("updated_at")
    def _times(self, value: datetime) -> str:
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()

    @classmethod
    def of(cls, row: WorkerScheduleEntry) -> "ScheduleEntryResponse":
        return cls(id=row.id, day_of_week=DayOfWeek(row.day_of_week), start_time=_hhmm(row.start_time),
                   end_time=_hhmm(row.end_time), active=row.active, updated_at=row.updated_at)


class WorkerScheduleResponse(BaseModel):
    worker_id: str
    entries: list[ScheduleEntryResponse]


class OperationsScheduleResponse(WorkerScheduleResponse):
    workforce_type: WorkforceType
    worker_active: bool


DayFilter = Annotated[DayOfWeek | None, Query()]


# --- Worker (read-only, session worker only) ------------------------------------


@router.get("/schedule", response_model=WorkerScheduleResponse)
def get_my_schedule(worker: CurrentWorkerRecord, db: DbSession,
                    day_of_week: DayFilter = None) -> WorkerScheduleResponse:
    """The worker's active schedule blocks, by day then start time."""
    return WorkerScheduleResponse(worker_id=worker.id, entries=[
        ScheduleEntryResponse.of(r) for r in schedule_for(db, worker.id, day_of_week, active_only=True)])


# --- DEV/OPERATIONS ONLY --------------------------------------------------------


class ScheduleEntryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day_of_week: DayOfWeek
    start_time: str = Field(pattern=_HHMM)
    end_time: str = Field(pattern=_HHMM)
    active: bool = True


class ScheduleUpdate(BaseModel):
    """The worker's whole schedule; blocks left out are deactivated."""

    model_config = ConfigDict(extra="forbid")

    entries: list[ScheduleEntryUpdate] = Field(max_length=100)


def _worker(db: DbSession, worker_id: str) -> Worker:
    worker = db.get(Worker, worker_id)
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    return worker


def _operations_view(db: DbSession, worker: Worker,
                     rows: list[WorkerScheduleEntry]) -> OperationsScheduleResponse:
    return OperationsScheduleResponse(worker_id=worker.id, workforce_type=WorkforceType(worker.workforce_type),
                                      worker_active=worker.active,
                                      entries=[ScheduleEntryResponse.of(r) for r in rows])


@dev_router.get("/workers/{worker_id}/schedule", response_model=OperationsScheduleResponse)
def get_worker_schedule(worker_id: str, _: OperationsActor, db: DbSession,
                        day_of_week: DayFilter = None) -> OperationsScheduleResponse:
    """Every block, active and inactive."""
    worker = _worker(db, worker_id)
    return _operations_view(db, worker, schedule_for(db, worker.id, day_of_week))


@dev_router.put("/workers/{worker_id}/schedule", response_model=OperationsScheduleResponse)
def put_worker_schedule(worker_id: str, body: ScheduleUpdate, _: OperationsActor, db: DbSession,
                        now: Now) -> OperationsScheduleResponse:
    worker = _worker(db, worker_id)
    blocks = [ScheduleBlock(day_of_week=e.day_of_week, start_time=_parse(e.start_time), end_time=_parse(e.end_time),
                            active=e.active) for e in body.entries]
    return _operations_view(db, worker, replace_schedule(db, worker, blocks, now))


# --- Exceptions (Module 35) -----------------------------------------------------


class ExceptionBlockResponse(BaseModel):
    start_time: str  # "HH:MM", local wall-clock time
    end_time: str


class ScheduleExceptionResponse(BaseModel):
    id: str
    worker_id: str
    exception_date: date  # calendar date in the operating timezone
    exception_type: ScheduleExceptionType
    reason: str | None
    active: bool
    blocks: list[ExceptionBlockResponse]  # empty for day_off
    updated_at: datetime

    @field_serializer("updated_at")
    def _times(self, value: datetime) -> str:
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()


class ScheduleExceptionListResponse(BaseModel):
    worker_id: str
    items: list[ScheduleExceptionResponse]


def _exceptions(db: DbSession, worker_id: str, rows: list[WorkerScheduleException]) -> ScheduleExceptionListResponse:
    blocks = blocks_of(db, [r.id for r in rows])
    return ScheduleExceptionListResponse(worker_id=worker_id, items=[_exception(r, blocks[r.id]) for r in rows])


def _exception(row: WorkerScheduleException,
               blocks: list[WorkerScheduleExceptionBlock]) -> ScheduleExceptionResponse:
    return ScheduleExceptionResponse(
        id=row.id, worker_id=row.worker_id, exception_date=row.exception_date,
        exception_type=ScheduleExceptionType(row.exception_type), reason=row.reason, active=row.active,
        blocks=[ExceptionBlockResponse(start_time=_hhmm(b.start_time), end_time=_hhmm(b.end_time)) for b in blocks],
        updated_at=row.updated_at)


# Calendar dates are strict YYYY-MM-DD (no times, no other formats).
_YMD = r"^\d{4}-\d{2}-\d{2}$"
FromDate = Annotated[str | None, Query(pattern=_YMD)]
ToDate = Annotated[str | None, Query(pattern=_YMD)]
ExceptionDate = Annotated[str, Path(pattern=_YMD)]


def _calendar_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ApiError(ErrorCode.VALIDATION, f"{value} is not a calendar date.") from None


@router.get("/schedule/exceptions", response_model=ScheduleExceptionListResponse)
def get_my_schedule_exceptions(worker: CurrentWorkerRecord, db: DbSession, from_date: FromDate = None,
                               to_date: ToDate = None) -> ScheduleExceptionListResponse:
    """The worker's own ACTIVE exceptions, by date (from/to inclusive)."""
    return _exceptions(db, worker.id, exceptions_for(db, worker.id, _calendar_date(from_date),
                                                     _calendar_date(to_date)))


class ExceptionBlockUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_time: str = Field(pattern=_HHMM)
    end_time: str = Field(pattern=_HHMM)


class ScheduleExceptionUpdate(BaseModel):
    """day_off: no blocks. working_override: one or more blocks."""

    model_config = ConfigDict(extra="forbid")

    exception_type: ScheduleExceptionType
    reason: str | None = Field(default=None, max_length=500)
    blocks: list[ExceptionBlockUpdate] = Field(default_factory=list, max_length=50)


@dev_router.get("/workers/{worker_id}/schedule/exceptions", response_model=ScheduleExceptionListResponse)
def get_worker_schedule_exceptions(worker_id: str, _: OperationsActor, db: DbSession, from_date: FromDate = None,
                                   to_date: ToDate = None,
                                   include_inactive: bool = False) -> ScheduleExceptionListResponse:
    """Active exceptions by date; `include_inactive=true` adds replaced and
    removed ones."""
    worker = _worker(db, worker_id)
    return _exceptions(db, worker.id, exceptions_for(db, worker.id, _calendar_date(from_date),
                                                     _calendar_date(to_date), include_inactive))


@dev_router.put("/workers/{worker_id}/schedule/exceptions/{exception_date}",
                response_model=ScheduleExceptionResponse)
def put_worker_schedule_exception(worker_id: str, exception_date: ExceptionDate, body: ScheduleExceptionUpdate,
                                  _: OperationsActor, db: DbSession, now: Now) -> ScheduleExceptionResponse:
    """Creates or replaces the date's exception (idempotent)."""
    worker = _worker(db, worker_id)
    reason = body.reason.strip() or None if body.reason else None
    on = _calendar_date(exception_date)
    assert on is not None
    row = put_exception(db, worker, on, body.exception_type, reason,
                        [(_parse(b.start_time), _parse(b.end_time)) for b in body.blocks], now)
    return _exception(row, blocks_of(db, [row.id])[row.id])


@dev_router.delete("/workers/{worker_id}/schedule/exceptions/{exception_date}",
                   response_model=ScheduleExceptionResponse)
def delete_worker_schedule_exception(worker_id: str, exception_date: ExceptionDate, _: OperationsActor,
                                     db: DbSession, now: Now) -> ScheduleExceptionResponse:
    """Deactivates the date's active exception (404 if none) and returns it."""
    worker = _worker(db, worker_id)
    on = _calendar_date(exception_date)
    assert on is not None
    row = remove_exception(db, worker.id, on, now)
    return _exception(row, blocks_of(db, [row.id])[row.id])


# --- Schedule impact on pending work (Module 40) ----------------------------------


class PendingWorkImpactResponse(BaseModel):
    work_type: WorkType
    job_id: str
    job_status: str
    offer_id: str | None  # the worker's live pending offer for the job, if any
    offer_expires_at: datetime | None
    scheduled_at: datetime
    estimated_duration_minutes: int
    schedule_coverage: ScheduleCoverage
    # Empty when covered; otherwise the one dispatch/acceptance reason.
    exclusion_reasons: list[str]

    @field_serializer("scheduled_at", "offer_expires_at")
    def _times(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()

    @classmethod
    def of(cls, item: PendingWorkImpact) -> "PendingWorkImpactResponse":
        covered = item.coverage == ScheduleCoverage.COVERED
        return cls(work_type=item.work_type, job_id=item.job.id, job_status=item.job.status,
                   offer_id=item.offer.id if item.offer else None,
                   offer_expires_at=item.offer.expires_at if item.offer else None,
                   scheduled_at=item.job.scheduled_at,
                   estimated_duration_minutes=item.job.estimated_duration_minutes,
                   schedule_coverage=item.coverage,
                   exclusion_reasons=[] if covered else [item.coverage.value])


class ScheduleImpactSummary(BaseModel):
    total_pending: int
    covered: int
    scheduled_off: int
    schedule_insufficient: int


class ScheduleImpactResponse(BaseModel):
    worker_id: str
    workforce_type: WorkforceType
    worker_active: bool
    # Informational only: the server time the report was computed at (never stored).
    evaluated_at: datetime
    summary: ScheduleImpactSummary
    items: list[PendingWorkImpactResponse]

    @field_serializer("evaluated_at")
    def _times(self, value: datetime) -> str:
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()


@dev_router.get("/workers/{worker_id}/schedule-impact", response_model=ScheduleImpactResponse)
def get_worker_schedule_impact(worker_id: str, _: OperationsActor, db: DbSession,
                               now: Now) -> ScheduleImpactResponse:
    """The worker's pending work (pre-assigned jobs awaiting acceptance and
    live pending offers) against their CURRENT schedule. Read only: changes
    no job, offer, schedule or event, and does not expire offers."""
    worker = _worker(db, worker_id)
    items = [PendingWorkImpactResponse.of(i) for i in pending_work_impact(db, worker.id, now)]

    def count(coverage: ScheduleCoverage) -> int:
        return sum(1 for i in items if i.schedule_coverage == coverage)

    return ScheduleImpactResponse(
        worker_id=worker.id, workforce_type=WorkforceType(worker.workforce_type), worker_active=worker.active,
        evaluated_at=now,
        summary=ScheduleImpactSummary(total_pending=len(items), covered=count(ScheduleCoverage.COVERED),
                                      scheduled_off=count(ScheduleCoverage.SCHEDULED_OFF),
                                      schedule_insufficient=count(ScheduleCoverage.SCHEDULE_INSUFFICIENT)),
        items=items)


# --- Operations actions on schedule impact (Module 41) ------------------------------


class ScheduleImpactActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1, max_length=64)
    action: ScheduleImpactAction


class ScheduleImpactActionResponse(BaseModel):
    worker_id: str
    job_id: str
    action: ScheduleImpactAction
    # The existing event that carries the action's outcome: "offer_rejected"
    # (reject_offer) or "dispatch_reopened" (unassign_worker).
    result: str
    # The current exclusion reason the action was taken for.
    schedule_coverage: ScheduleCoverage
    job_status: str
    job_assigned_worker_id: str | None
    # The offer the action closed; null when an unassign_worker release had
    # no pending offer to close (Module 43).
    offer: OfferResponse | None


@dev_router.post("/workers/{worker_id}/schedule-impact/actions", response_model=ScheduleImpactActionResponse)
def act_on_schedule_impact(worker_id: str, body: ScheduleImpactActionRequest, actor: OperationsActor,
                           db: DbSession, now: Now) -> ScheduleImpactActionResponse:
    """One explicit operations action on one job of the worker's pending
    work, re-validated against current state and schedule. Supported:
    `reject_offer` (dispatched offers only) and `unassign_worker`
    (pre-assigned ASSIGNED/OFFERED jobs, Modules 42/43)."""
    worker = _worker(db, worker_id)
    offer: JobOffer | None
    if body.action == ScheduleImpactAction.UNASSIGN_WORKER:
        release, reason = unassign_uncovered_preassigned(db, worker.id, body.job_id, actor.subject, now)
        job, offer, result = release.job, release.closed_offer, JobEventType.DISPATCH_REOPENED
    else:
        job, offer, reason = reject_uncovered_offer(db, worker.id, body.job_id, actor.subject, now)
        result = JobEventType.OFFER_REJECTED
    return ScheduleImpactActionResponse(
        worker_id=worker.id, job_id=job.id, action=body.action, result=result.value,
        schedule_coverage=ScheduleCoverage(reason.value), job_status=job.status,
        job_assigned_worker_id=job.assigned_worker_id,
        offer=OfferResponse.from_offer(offer) if offer is not None else None)
