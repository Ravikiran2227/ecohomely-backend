"""Instant Cycle 4: scheduler monitoring (INSTANT_SCHEDULER_ENABLED; absent — 404 — while off).

    GET /dev/operations/scheduler   (re-mounted at /operations/scheduler)
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from pydantic import BaseModel, field_serializer

from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.scheduler.runner import status
from app.workers.dependencies import DbSession


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class TaskStatusResponse(BaseModel):
    task: str
    enabled: bool
    interval_seconds: int
    last_started_at: datetime | None
    last_finished_at: datetime | None
    last_status: str | None
    consecutive_failures: int
    last_error_type: str | None
    next_run_at: datetime | None
    stale: bool

    @field_serializer("last_started_at", "last_finished_at", "next_run_at")
    def _times(self, value: datetime | None) -> str | None:
        return _utc(value)


class SchedulerStatusResponse(BaseModel):
    enabled: bool
    generated_at: datetime
    tasks: list[TaskStatusResponse]

    @field_serializer("generated_at")
    def _at(self, value: datetime) -> str | None:
        return _utc(value)


dev_operations_router = APIRouter(prefix="/dev/operations/scheduler", tags=["dev operations"])


@dev_operations_router.get("", response_model=SchedulerStatusResponse)
def scheduler_status(request: Request, _: OperationsActor, db: DbSession, now: Now) -> SchedulerStatusResponse:
    settings = request.app.state.settings
    return SchedulerStatusResponse(enabled=settings.instant_scheduler_enabled, generated_at=now,
                                   tasks=[TaskStatusResponse(**t) for t in status(db, settings, now)])
