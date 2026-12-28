"""Phase 2.5B: evidence upload and signed-read routes.

Worker (Firebase / dev worker identity; the worker comes from the session):

    POST /api/v1/worker/jobs/{job_id}/evidence/uploads                     upload intent (201)
    POST /api/v1/worker/jobs/{job_id}/evidence/uploads/{upload_id}/complete server finalisation
    GET  /api/v1/worker/jobs/{job_id}/evidence/uploads                     the caller's uploads
    POST /api/v1/worker/jobs/{job_id}/evidence/{evidence_id}/access        signed read (own job)

Quality Reviewer (`quality_reviewer` grant; same scope as the review packet):

    POST /api/v1/quality/jobs/{job_id}/evidence/{evidence_id}/access       (+ /dev/quality/... in dev)

Operations (`operations` grant):

    POST /api/v1/operations/jobs/{job_id}/evidence/{evidence_id}/access    (+ /dev/operations/... in dev)

The customer route is `GET /customer/jobs/{job_id}/photos` in `app.jobroom.router` (owner, 2026-12-28, replacing U4):
their own job, before/after only, after the partner submitted them. Every signed read is audited in
`evidence_access_log`; without a configured storage provider every route
here answers 503 `evidence_storage_unavailable`.

Phase 2.6: a read refused to an authenticated principal of the route's role
(another worker's job, a job outside the review scope, evidence that is not
this job's, evidence with no stored photo) is audited too
(`signed_read_denied`, `service.record_denied_read`); the response is
unchanged. Missing or invalid credentials and a missing role grant are
refused before any job is looked at (401/403) and are not job events."""

from collections.abc import Callable

from fastapi import APIRouter

from app.auth.dependencies import CurrentWorker
from app.auth.dev_actors import OperationsActor, QualityActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.evidence import service
from app.evidence.dependencies import AppEvidenceLimits, AppEvidenceStorage
from app.evidence.models import AuditActorType, DenialReason
from app.evidence.schemas import (
    EvidenceAccessResponse, UploadEnvelope, UploadIntentRequest, UploadIntentResponse, UploadListResponse,
)
from app.jobs.models import Job
from app.jobs.transitions import load_job, load_owned_job
from app.workers.dependencies import CurrentWorkerRecord, DbSession

worker_router = APIRouter(prefix="/worker/jobs", tags=["evidence"])
quality_router = APIRouter(prefix="/quality/jobs", tags=["quality"])  # production (staff realm)
quality_dev_router = APIRouter(prefix="/dev/quality/jobs", tags=["dev quality"])
operations_dev_router = APIRouter(prefix="/dev/operations/jobs", tags=["dev operations"])  # re-mounted in production


def _job_in_scope(db: DbSession, now: Now, job_id: str, load: Callable[[], Job], *, actor_type: AuditActorType,
                  actor_id: str, out_of_scope: DenialReason) -> Job:
    """`load()` decides exactly as before; a refusal is audited, then re-raised unchanged."""
    try:
        return load()
    except ApiError as error:
        if error.code in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND):
            reason = out_of_scope if db.get(Job, job_id) is not None else DenialReason.JOB_NOT_FOUND
            service.record_denied_read(db, job_id=job_id, evidence_id=None, actor_type=actor_type,
                                       actor_id=actor_id, reason=reason, status=error.status_code, now=now)
        raise


@worker_router.post("/{job_id}/evidence/uploads", response_model=UploadIntentResponse, status_code=201)
def create_upload(job_id: str, body: UploadIntentRequest, identity: CurrentWorker, _: CurrentWorkerRecord,
                  db: DbSession, now: Now, storage: AppEvidenceStorage,
                  limits: AppEvidenceLimits) -> UploadIntentResponse:
    """A pending upload and a short-lived signed PUT for the photo. 403 for
    another worker's job; 409 `job_not_accepting_evidence` outside
    SCOPE_CONFIRMED / IN_PROGRESS / CHECKLIST_COMPLETED; 422 type/size."""
    return service.create_upload(db, storage, limits, job_id, identity, body, now)


@worker_router.post("/{job_id}/evidence/uploads/{upload_id}/complete", response_model=UploadEnvelope)
def complete_upload(job_id: str, upload_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                    db: DbSession, now: Now, storage: AppEvidenceStorage,
                    limits: AppEvidenceLimits) -> UploadEnvelope:
    """Validates and stores the uploaded photo: `verified` or `rejected`
    (with `rejected_reason`), or `expired`. 409 `upload_not_found` while no
    bytes were uploaded; 503 when storage fails (still pending)."""
    return UploadEnvelope(upload=service.complete_upload(db, storage, limits, job_id, upload_id, identity, now))


@worker_router.get("/{job_id}/evidence/uploads", response_model=UploadListResponse)
def list_uploads(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                 _storage: AppEvidenceStorage) -> UploadListResponse:
    return UploadListResponse(items=service.list_uploads(db, job_id, identity))


@worker_router.post("/{job_id}/evidence/{evidence_id}/access", response_model=EvidenceAccessResponse)
def worker_evidence_access(job_id: str, evidence_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                           db: DbSession, now: Now, storage: AppEvidenceStorage,
                           limits: AppEvidenceLimits) -> EvidenceAccessResponse:
    job = _job_in_scope(db, now, job_id, lambda: load_owned_job(db, job_id, identity),
                        actor_type=AuditActorType.WORKER, actor_id=identity.worker_id,
                        out_of_scope=DenialReason.NOT_ASSIGNED_WORKER)
    return service.issue_signed_read(db, storage, limits, job, evidence_id, actor_type=AuditActorType.WORKER,
                                     actor_id=identity.worker_id, now=now)


def quality_evidence_access(job_id: str, evidence_id: str, actor: QualityActor, db: DbSession, now: Now,
                            storage: AppEvidenceStorage, limits: AppEvidenceLimits) -> EvidenceAccessResponse:
    """Only for a job with a quality review (else 404, as for the review
    packet); earlier jobs of a re-clean chain have their own review."""
    from app.quality.router import reviewable_job

    job = _job_in_scope(db, now, job_id, lambda: reviewable_job(db, job_id),
                        actor_type=AuditActorType.QUALITY_REVIEWER, actor_id=actor.subject,
                        out_of_scope=DenialReason.OUTSIDE_REVIEW_SCOPE)
    return service.issue_signed_read(db, storage, limits, job, evidence_id,
                                     actor_type=AuditActorType.QUALITY_REVIEWER, actor_id=actor.subject, now=now)


def operations_evidence_access(job_id: str, evidence_id: str, actor: OperationsActor, db: DbSession, now: Now,
                               storage: AppEvidenceStorage, limits: AppEvidenceLimits) -> EvidenceAccessResponse:
    job = _job_in_scope(db, now, job_id, lambda: load_job(db, job_id), actor_type=AuditActorType.OPERATIONS,
                        actor_id=actor.subject, out_of_scope=DenialReason.JOB_NOT_FOUND)
    return service.issue_signed_read(db, storage, limits, job, evidence_id, actor_type=AuditActorType.OPERATIONS,
                                     actor_id=actor.subject, now=now)


for _router in (quality_router, quality_dev_router):
    _router.add_api_route("/{job_id}/evidence/{evidence_id}/access", quality_evidence_access, methods=["POST"],
                          response_model=EvidenceAccessResponse)
operations_dev_router.add_api_route("/{job_id}/evidence/{evidence_id}/access", operations_evidence_access,
                                    methods=["POST"], response_model=EvidenceAccessResponse)
