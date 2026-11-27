"""Instant Cycle 3: dispatch monitoring (INSTANT_AUTO_DISPATCH_ENABLED).

    GET /operations/dispatch-attempts?job_id=&outcome=&limit=&offset=

Manual reassignment uses the existing Operations routes (expire an offer,
release a pre-assignment, offer to a chosen worker)."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, field_serializer

from app.auth.dev_actors import OperationsActor
from app.autodispatch import service
from app.autodispatch.models import AttemptOutcome, DispatchAttempt
from app.workers.dependencies import DbSession


class DispatchAttemptResponse(BaseModel):
    id: int
    run_id: str
    job_id: str
    outcome: AttemptOutcome
    worker_id: str | None
    offer_id: str | None
    reason: str | None
    created_at: datetime

    @field_serializer("created_at")
    def _utc(self, value: datetime) -> str:
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()

    @classmethod
    def of(cls, a: DispatchAttempt) -> "DispatchAttemptResponse":
        return cls(id=a.id, run_id=a.run_id, job_id=a.job_id, outcome=AttemptOutcome(a.outcome), worker_id=a.worker_id,
                   offer_id=a.offer_id, reason=a.reason, created_at=a.created_at)


class DispatchAttemptPage(BaseModel):
    items: list[DispatchAttemptResponse]
    limit: int
    offset: int
    total: int
    has_more: bool


dev_operations_router = APIRouter(prefix="/dev/operations/dispatch-attempts", tags=["dev operations"])


def list_attempts(_: OperationsActor, db: DbSession, job_id: Annotated[str | None, Query(max_length=64)] = None,
                  outcome: AttemptOutcome | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50,
                  offset: Annotated[int, Query(ge=0)] = 0) -> DispatchAttemptPage:
    """Newest first."""
    rows, total = service.attempts(db, job_id=job_id, outcome=outcome, limit=limit, offset=offset)
    return DispatchAttemptPage(items=[DispatchAttemptResponse.of(r) for r in rows], limit=limit, offset=offset,
                               total=total, has_more=offset + len(rows) < total)


dev_operations_router.add_api_route("", list_attempts, methods=["GET"], response_model=DispatchAttemptPage)
