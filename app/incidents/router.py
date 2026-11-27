"""Phase 2.8C: incident routes.

Worker (Firebase worker in production, dev worker token in development):

    GET  /api/v1/worker/incident-contact                    the approved Operations contact (or unavailable)
    POST /api/v1/worker/incidents                           report (Idempotency-Key)   201 / 200 replay
    GET  /api/v1/worker/incidents                           own incidents, newest first
    GET  /api/v1/worker/incidents/{incident_id}             own incident, own notes, status history
    POST /api/v1/worker/incidents/{incident_id}/notes       add a note (Idempotency-Key)

Operations (`/dev/operations/...` in development; re-mounted as
`/api/v1/operations/...` for Entra staff with the `operations` grant):

    GET  /api/v1/operations/incidents?status=&severity=&job_id=&limit=&offset=
    GET  /api/v1/operations/incidents/{incident_id}         full record, all notes, audit history
    POST /api/v1/operations/incidents/{incident_id}/notes   internal note (Idempotency-Key)
    POST /api/v1/operations/incidents/{incident_id}/status  approved transition only

No route sends SMS, email or push messages, alerts anyone, or touches the
job (status, events, offers, assignment)."""

from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response

from app.auth.dependencies import CurrentWorker
from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.incidents import service
from app.incidents.models import (
    ALLOWED_TRANSITIONS, IncidentActorType, IncidentSeverity, IncidentStatus,
)
from app.incidents.schemas import (
    IncidentNoteRequest, IncidentReportRequest, IncidentStatusRequest, OperationsContact, OperationsIncidentList,
    OperationsIncidentResponse, OperationsIncidentSummary, WorkerIncidentList, WorkerIncidentResponse,
    WorkerIncidentSummary, WorkerNoteResponse,
)
from app.jobs.models import Job
from app.workers.dependencies import CurrentWorkerRecord, DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]

worker_router = APIRouter(prefix="/worker", tags=["incidents"])
dev_operations_router = APIRouter(prefix="/dev/operations/incidents", tags=["dev operations"])


def _contact_phone(request: Request) -> str:
    return request.app.state.settings.incident_operations_contact_phone


# --- Worker ----------------------------------------------------------------------------------------------------


@worker_router.get("/incident-contact", response_model=OperationsContact)
def incident_contact(request: Request, _: CurrentWorker, __: CurrentWorkerRecord) -> OperationsContact:
    """The approved Operations contact for urgent incidents; `available:
    false` when none is configured. Nothing is sent to anyone."""
    return OperationsContact.from_setting(_contact_phone(request))


@worker_router.post("/incidents", response_model=WorkerIncidentResponse, status_code=201)
def report(body: IncidentReportRequest, key: IdempotencyKey, identity: CurrentWorker, _: CurrentWorkerRecord,
           db: DbSession, now: Now, request: Request, response: Response) -> WorkerIncidentResponse:
    """201: reported on the caller's own assigned job. 200: a replay of the
    same key and body. 404 unknown job; 403 another worker's job; 409 key
    reused for another body; 422 invalid body or key. The job is unchanged."""
    incident, created = service.report_incident(
        db, identity, key, job_id=body.job_id, incident_type=body.incident_type, severity=body.severity,
        title=body.title, description=body.description, now=now)
    if not created:
        response.status_code = 200
    return _worker_view(db, incident, request)


@worker_router.get("/incidents", response_model=WorkerIncidentList)
def my_incidents(identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession, limit: Limit = 50,
                 offset: Offset = 0) -> WorkerIncidentList:
    rows, total = service.worker_incidents(db, identity, limit, offset)
    return WorkerIncidentList(items=[WorkerIncidentSummary.of(r) for r in rows], limit=limit, offset=offset,
                              total=total, has_more=offset + len(rows) < total)


@worker_router.get("/incidents/{incident_id}", response_model=WorkerIncidentResponse)
def my_incident(incident_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                request: Request) -> WorkerIncidentResponse:
    """404 for an unknown incident or another worker's."""
    return _worker_view(db, service.worker_incident(db, identity, incident_id), request)


@worker_router.post("/incidents/{incident_id}/notes", response_model=WorkerNoteResponse, status_code=201)
def worker_note(incident_id: str, body: IncidentNoteRequest, key: IdempotencyKey, identity: CurrentWorker,
                _: CurrentWorkerRecord, db: DbSession, now: Now, response: Response) -> WorkerNoteResponse:
    incident = service.worker_incident(db, identity, incident_id)
    note, created = service.add_note(db, incident, service.Actor(IncidentActorType.WORKER, identity.worker_id),
                                     key, body.body, now)
    if not created:
        response.status_code = 200
    return WorkerNoteResponse(id=note.id, incident_id=incident.id, body=note.body, created_at=note.created_at)


def _worker_view(db: DbSession, incident: service.Incident, request: Request) -> WorkerIncidentResponse:
    return WorkerIncidentResponse.build(
        incident, service.notes_for(db, incident.id, author_type=IncidentActorType.WORKER),
        service.events_for(db, incident.id), _contact_phone(request))


# --- Operations ------------------------------------------------------------------------------------------------


def queue(_: OperationsActor, db: DbSession, status: IncidentStatus | None = None,
          severity: IncidentSeverity | None = None, job_id: Annotated[str | None, Query(max_length=64)] = None,
          limit: Limit = 50, offset: Offset = 0) -> OperationsIncidentList:
    """Every incident, newest first; filters narrow the list."""
    rows, total = service.incident_queue(db, status=status, severity=severity, job_id=job_id, limit=limit,
                                         offset=offset)
    return OperationsIncidentList(items=[OperationsIncidentSummary.of(r) for r in rows], limit=limit,
                                  offset=offset, total=total, has_more=offset + len(rows) < total)


def detail(incident_id: str, _: OperationsActor, db: DbSession) -> OperationsIncidentResponse:
    return _operations_view(db, service.load_incident(db, incident_id))


def operations_note(incident_id: str, body: IncidentNoteRequest, key: IdempotencyKey, actor: OperationsActor,
                    db: DbSession, now: Now, response: Response) -> OperationsIncidentResponse:
    """An internal note (never shown to the worker). 201, or 200 for a replay."""
    incident = service.load_incident(db, incident_id)
    _, created = service.add_note(db, incident, service.Actor(IncidentActorType.OPERATIONS, actor.subject), key,
                                  body.body, now)
    response.status_code = 201 if created else 200
    return _operations_view(db, incident)


def change_status(incident_id: str, body: IncidentStatusRequest, actor: OperationsActor, db: DbSession,
                  now: Now) -> OperationsIncidentResponse:
    """409 `invalid_transition` for anything but an approved move (today only
    reported -> acknowledged); 409 `stale_status` when another change won."""
    incident = service.change_status(db, service.load_incident(db, incident_id), body.to_status,
                                     service.Actor(IncidentActorType.OPERATIONS, actor.subject), now, body.reason)
    return _operations_view(db, incident)


def _operations_view(db: DbSession, incident: service.Incident) -> OperationsIncidentResponse:
    job = db.get(Job, incident.job_id)
    assert job is not None  # FK RESTRICT
    allowed = sorted(ALLOWED_TRANSITIONS.get(IncidentStatus(incident.status), frozenset()))
    return OperationsIncidentResponse.build(incident, job.status, service.notes_for(db, incident.id),
                                            service.events_for(db, incident.id), allowed)


dev_operations_router.add_api_route("", queue, methods=["GET"], response_model=OperationsIncidentList)
dev_operations_router.add_api_route("/{incident_id}", detail, methods=["GET"],
                                    response_model=OperationsIncidentResponse)
dev_operations_router.add_api_route("/{incident_id}/notes", operations_note, methods=["POST"], status_code=201,
                                    response_model=OperationsIncidentResponse)
dev_operations_router.add_api_route("/{incident_id}/status", change_status, methods=["POST"],
                                    response_model=OperationsIncidentResponse)
