"""Phase 2.8D: scope-change routes.

Worker (Firebase worker in production, dev worker token in development):

    POST /api/v1/worker/jobs/{job_id}/scope-changes    request (Idempotency-Key)   201 / 200 replay
    GET  /api/v1/worker/jobs/{job_id}/scope-changes    own requests for that job
    GET  /api/v1/worker/scope-changes                  own requests, newest first
    GET  /api/v1/worker/scope-changes/{scope_change_id}

Operations (`/dev/operations/...` in development; re-mounted as
`/api/v1/operations/...` for Entra staff with the `operations` grant):

    GET  /api/v1/operations/scope-changes?status=&job_id=&limit=&offset=
    GET  /api/v1/operations/scope-changes/{scope_change_id}
    POST /api/v1/operations/scope-changes/{scope_change_id}/decision   {"decision", "reason"?}

No route changes the job (price, schedule, assignment, status, dispatch,
events) or sends any message."""

from typing import Annotated

from fastapi import APIRouter, Header, Query, Response

from app.auth.dependencies import CurrentWorker
from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.jobs.models import Job
from app.jobs.transitions import load_owned_job
from app.scope_changes import service
from app.scope_changes.models import ScopeChangeActorType, ScopeChangeStatus
from app.scope_changes.schemas import (
    OperationsScopeChangeList, OperationsScopeChangeResponse, OperationsScopeChangeSummary,
    ScopeChangeDecisionRequest, ScopeChangeRequest, WorkerScopeChangeList, WorkerScopeChangeResponse,
    WorkerScopeChangeSummary,
)
from app.workers.dependencies import CurrentWorkerRecord, DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]

worker_router = APIRouter(prefix="/worker", tags=["scope changes"])
dev_operations_router = APIRouter(prefix="/dev/operations/scope-changes", tags=["dev operations"])


# --- Worker ----------------------------------------------------------------------------------------------------


@worker_router.post("/jobs/{job_id}/scope-changes", response_model=WorkerScopeChangeResponse, status_code=201)
def request_change(job_id: str, body: ScopeChangeRequest, key: IdempotencyKey, identity: CurrentWorker,
                   _: CurrentWorkerRecord, db: DbSession, now: Now, response: Response) -> WorkerScopeChangeResponse:
    """201: a `pending` request on the caller's own job. 200: a replay of
    the same key and body. 404 unknown job; 403 another worker's job; 409
    `job_not_accepting_scope_changes` outside ARRIVED / SCOPE_CONFIRMED /
    IN_PROGRESS / CHECKLIST_COMPLETED, or the key reused for another body;
    422 invalid body or key. The job is never changed."""
    change, created = service.request_scope_change(
        db, identity, key, job_id=job_id, change_type=body.change_type, priority=body.priority, title=body.title,
        description=body.description, requested_scope=body.requested_scope,
        requested_quantity=body.requested_quantity, now=now)
    if not created:
        response.status_code = 200
    return WorkerScopeChangeResponse.build(change, service.events_for(db, change.id))


@worker_router.get("/jobs/{job_id}/scope-changes", response_model=WorkerScopeChangeList)
def job_changes(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession, limit: Limit = 50,
                offset: Offset = 0) -> WorkerScopeChangeList:
    """The caller's own requests for their own job (404 / 403 otherwise)."""
    load_owned_job(db, job_id, identity)
    rows, total = service.worker_scope_changes(db, identity, limit, offset, job_id=job_id)
    return WorkerScopeChangeList(items=[WorkerScopeChangeSummary.of(r) for r in rows], limit=limit, offset=offset,
                                 total=total, has_more=offset + len(rows) < total)


@worker_router.get("/scope-changes", response_model=WorkerScopeChangeList)
def my_changes(identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession, limit: Limit = 50,
               offset: Offset = 0) -> WorkerScopeChangeList:
    rows, total = service.worker_scope_changes(db, identity, limit, offset)
    return WorkerScopeChangeList(items=[WorkerScopeChangeSummary.of(r) for r in rows], limit=limit, offset=offset,
                                 total=total, has_more=offset + len(rows) < total)


@worker_router.get("/scope-changes/{scope_change_id}", response_model=WorkerScopeChangeResponse)
def my_change(scope_change_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
              db: DbSession) -> WorkerScopeChangeResponse:
    """404 for an unknown request or another worker's."""
    change = service.worker_scope_change(db, identity, scope_change_id)
    return WorkerScopeChangeResponse.build(change, service.events_for(db, change.id))


# --- Operations ------------------------------------------------------------------------------------------------


def queue(_: OperationsActor, db: DbSession, status: ScopeChangeStatus | None = None,
          job_id: Annotated[str | None, Query(max_length=64)] = None, limit: Limit = 50,
          offset: Offset = 0) -> OperationsScopeChangeList:
    """Every request, newest first; filters narrow the list."""
    rows, total = service.scope_change_queue(db, status=status, job_id=job_id, limit=limit, offset=offset)
    return OperationsScopeChangeList(items=[OperationsScopeChangeSummary.of(r) for r in rows], limit=limit,
                                     offset=offset, total=total, has_more=offset + len(rows) < total)


def detail(scope_change_id: str, _: OperationsActor, db: DbSession) -> OperationsScopeChangeResponse:
    return _operations_view(db, service.load_scope_change(db, scope_change_id))


def decide(scope_change_id: str, body: ScopeChangeDecisionRequest, actor: OperationsActor, db: DbSession,
           now: Now) -> OperationsScopeChangeResponse:
    """The one decision. 422 a rejection without a reason; 409
    `already_decided` (nothing written) once any decision exists. The job is
    never changed."""
    change = service.decide(db, service.load_scope_change(db, scope_change_id), ScopeChangeStatus(body.decision),
                            body.reason, service.Actor(ScopeChangeActorType.OPERATIONS, actor.subject), now)
    return _operations_view(db, change)


def _operations_view(db: DbSession, change: service.ScopeChange) -> OperationsScopeChangeResponse:
    job = db.get(Job, change.job_id)
    assert job is not None  # FK RESTRICT
    return OperationsScopeChangeResponse.build(change, job.status, service.events_for(db, change.id))


dev_operations_router.add_api_route("", queue, methods=["GET"], response_model=OperationsScopeChangeList)
dev_operations_router.add_api_route("/{scope_change_id}", detail, methods=["GET"],
                                    response_model=OperationsScopeChangeResponse)
dev_operations_router.add_api_route("/{scope_change_id}/decision", decide, methods=["POST"],
                                    response_model=OperationsScopeChangeResponse)
