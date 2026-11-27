"""Phase 2.5B: the evidence upload lifecycle, signed reads and their audit.

    intent    POST …/evidence/uploads              pending + signed PUT to incoming/
    upload    client PUTs the bytes to storage     (no backend call)
    complete  POST …/evidence/uploads/{id}/complete
              (row locked) server reads incoming/, validates, strips metadata,
              re-encodes as JPEG, hashes, rejects duplicates, writes
              evidence/…jpg, reads it back and compares the hash, COMMITS
              `verified`, and only then deletes the raw incoming/ object
              → verified | rejected (raw kept in quarantine)
    submit    POST …/evidence (existing) with `upload_id` items
    read      POST …/evidence/{id}/access          short-lived signed GET, audited

Every trust-bearing field is server-computed; the client's declared type
and size are diagnostics only. Uploads are allowed only while the caller is
the job's assigned worker and the job is SCOPE_CONFIRMED, IN_PROGRESS or
CHECKLIST_COMPLETED (U6) — no status is added or changed here.

Storage I/O failures fail closed (503, nothing becomes verified). Rejections
and expiries are recorded (200 with the final state) rather than raised, so
they persist. Signed URLs, storage keys and image bytes are never logged.

Phase 2.5C raw upload lifecycle (`docs/phase2_5c_azure_evidence_storage.md`):
the raw object is the only copy until the processed JPEG is stored, read
back and the upload's `verified` state is committed — so it is deleted only
after that commit (a failed deletion is retried by
`app.evidence.lifecycle.cleanup_raw_uploads`). A transient failure keeps the
upload pending with its raw object, counts an attempt (committed even though
the request fails) and may be retried up to `max_completion_attempts`.
Rejected and expired raw objects stay in the private holding area
(quarantine, never readable through the API) until the cleanup removes them.
A raw object is never evidence: only `evidence/…` objects of verified
uploads are ever served or verified.

M10/R1: image decoding is limited per process
(`app.evidence.processing.MAX_CONCURRENT_DECODES`). When no decode slot
frees up in time the completion answers 503 `evidence_processing_busy`
WITHOUT counting an attempt or changing the upload (nothing went wrong
with it); the client retries later."""

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.identity import AuthenticatedWorker
from app.core.config import Settings
from app.core.errors import ApiError, ErrorCode
from app.evidence.models import (
    AuditAction, AuditActorType, DenialReason, EvidenceAccessLog, EvidenceUpload, RejectionReason, UploadStatus,
)
from app.evidence.processing import ImageProcessingBusy, ImageRejected, ProcessedImage, decode_slot, process_image
from app.evidence.schemas import (
    EvidenceAccessResponse, SignedUploadRequest, UploadIntentRequest, UploadIntentResponse, UploadResponse,
)
from app.evidence.storage import (
    EvidenceStorage, EvidenceStorageUnavailable, SignedRequest, evidence_key, incoming_key,
)
from app.evidence.verifier import upload_backs_evidence
from app.jobs.completion_models import JobEvidence
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.jobs.transitions import load_owned_job

logger = logging.getLogger(__name__)
# Phase 2.6: one line per refused signed read (security monitoring); never a URL, key or token.
access_logger = logging.getLogger("app.evidence.access")

# U6: the existing lifecycle statuses in which the assigned worker may upload.
UPLOAD_STATUSES = frozenset({JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED})
ACTIVE_STATUSES = (UploadStatus.PENDING.value, UploadStatus.VERIFIED.value)
STORED_CONTENT_TYPE = "image/jpeg"


@dataclass(frozen=True)
class EvidenceLimits:
    max_bytes: int = 10 * 1024 * 1024
    upload_url_ttl: timedelta = timedelta(seconds=600)
    pending_ttl: timedelta = timedelta(seconds=3600)
    read_url_ttl: timedelta = timedelta(seconds=300)
    max_uploads_per_job: int = 50
    max_completion_attempts: int = 5
    quarantine: timedelta = timedelta(hours=72)

    @classmethod
    def from_settings(cls, settings: Settings) -> "EvidenceLimits":
        return cls(max_bytes=settings.evidence_upload_max_bytes,
                   upload_url_ttl=timedelta(seconds=settings.evidence_upload_url_ttl_seconds),
                   pending_ttl=timedelta(seconds=settings.evidence_pending_upload_ttl_seconds),
                   read_url_ttl=timedelta(seconds=settings.evidence_read_url_ttl_seconds),
                   max_uploads_per_job=settings.evidence_max_uploads_per_job,
                   max_completion_attempts=settings.evidence_max_completion_attempts,
                   quarantine=timedelta(hours=settings.evidence_quarantine_hours))


def storage_unavailable() -> ApiError:
    return ApiError(ErrorCode.UNAVAILABLE, "Evidence storage is unavailable. Please try again.",
                    details={"reason": "evidence_storage_unavailable"})


def _aware(value: datetime) -> datetime:
    """Stored times are UTC; SQLite returns them naive."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _expired(upload: EvidenceUpload, now: datetime) -> bool:
    return now >= _aware(upload.expires_at)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _audit(db: Session, *, job_id: str, action: AuditAction, actor_type: AuditActorType, actor_id: str | None,
           now: datetime, upload_id: str | None = None, evidence_id: str | None = None,
           details: dict[str, Any] | None = None) -> None:
    db.add(EvidenceAccessLog(job_id=job_id, upload_id=upload_id, evidence_id=evidence_id, action=action.value,
                             actor_type=actor_type.value, actor_id=actor_id, created_at=now, details=details))
    db.flush()


def submitted_upload_ids(db: Session, upload_ids: list[str]) -> set[str]:
    if not upload_ids:
        return set()
    return set(db.scalars(select(JobEvidence.evidence_upload_id)
                          .where(JobEvidence.evidence_upload_id.in_(upload_ids))).all())  # type: ignore[arg-type]


def _response(db: Session, row: EvidenceUpload) -> UploadResponse:
    return UploadResponse.from_row(row, submitted=row.id in submitted_upload_ids(db, [row.id]))


def _require_accepting_uploads(job: Job) -> None:
    if JobStatus(job.status) not in UPLOAD_STATUSES:
        raise ApiError(ErrorCode.CONFLICT, "This job is not accepting evidence uploads.",
                       details={"reason": "job_not_accepting_evidence", "current_status": job.status})


def _owned_upload(db: Session, job: Job, worker: AuthenticatedWorker, upload_id: str) -> EvidenceUpload:
    """404 for an upload of another job or worker (its existence is not disclosed)."""
    upload = db.get(EvidenceUpload, upload_id)
    if upload is None or upload.job_id != job.id or upload.worker_id != worker.worker_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Upload not found.")
    return upload


def _sign_upload(storage: EvidenceStorage, upload: EvidenceUpload, limits: EvidenceLimits,
                 now: datetime) -> SignedRequest:
    """Called before a new upload row is inserted, so a storage outage
    leaves nothing behind (no reliance on rolling back)."""
    expires_at = min(now + limits.upload_url_ttl, _aware(upload.expires_at))
    try:
        return storage.signed_upload(upload.incoming_key, content_type=upload.declared_content_type,
                                     max_bytes=limits.max_bytes, expires_at=expires_at)
    except EvidenceStorageUnavailable:
        raise storage_unavailable() from None


def delete_raw(db: Session, storage: EvidenceStorage, upload: EvidenceUpload, *, actor_type: AuditActorType,
               actor_id: str | None, now: datetime) -> bool:
    """Deletes the upload's raw `incoming/` object — call only once the
    upload's final state is COMMITTED. Records `incoming_deleted_at` and an
    audit row (committed by the caller). False when storage is unavailable:
    the raw object stays for `cleanup_raw_uploads`. Logs the upload id only."""
    key = incoming_key(upload.job_id, upload.id)
    if upload.incoming_key != key:  # never anything but this upload's holding-area object
        raise RuntimeError(f"Upload {upload.id} has an unexpected raw object key.")
    try:
        storage.delete(key)
    except EvidenceStorageUnavailable:
        logger.warning("Could not remove the raw object of upload %s; left for the raw cleanup.", upload.id)
        return False
    upload.incoming_deleted_at = now
    db.flush()
    _audit(db, job_id=upload.job_id, upload_id=upload.id, action=AuditAction.INCOMING_DELETED,
           actor_type=actor_type, actor_id=actor_id, now=now, details={"status": upload.status})
    return True


def _move(db: Session, upload: EvidenceUpload, now: datetime, **values: Any) -> bool:
    """Compare-and-set from PENDING; False if another request moved it first."""
    moved = db.execute(
        update(EvidenceUpload)
        .where(EvidenceUpload.id == upload.id, EvidenceUpload.status == UploadStatus.PENDING.value)
        .values(updated_at=now, **values)
        .execution_options(synchronize_session=False)
    ).rowcount  # type: ignore[attr-defined]
    db.refresh(upload)
    return moved == 1


def _expire(db: Session, upload: EvidenceUpload, worker: AuthenticatedWorker, now: datetime) -> None:
    if _move(db, upload, now, status=UploadStatus.EXPIRED.value):
        _audit(db, job_id=upload.job_id, upload_id=upload.id, action=AuditAction.UPLOAD_EXPIRED,
               actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now)


def _reject(db: Session, storage: EvidenceStorage, upload: EvidenceUpload, worker: AuthenticatedWorker,
            reason: RejectionReason, now: datetime) -> UploadResponse:
    """Terminal. The raw object is kept (quarantine) until the raw cleanup."""
    if _move(db, upload, now, status=UploadStatus.REJECTED.value, rejected_reason=reason.value):
        _audit(db, job_id=upload.job_id, upload_id=upload.id, action=AuditAction.UPLOAD_REJECTED,
               actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now,
               details={"reason": reason.value})
    return _response(db, upload)


# --- Intent -------------------------------------------------------------------


def create_upload(db: Session, storage: EvidenceStorage, limits: EvidenceLimits, job_id: str,
                  worker: AuthenticatedWorker, body: UploadIntentRequest, now: datetime) -> UploadIntentResponse:
    """A pending upload and a signed PUT to its `incoming/` key. Repeating
    the same `client_upload_id` returns the same upload (with a fresh signed
    URL while it is still pending); repeating it with a different type,
    content type or size is 409 `idempotency_conflict`."""
    job = load_owned_job(db, job_id, worker)
    _require_accepting_uploads(job)
    if body.size_bytes > limits.max_bytes:
        raise ApiError(ErrorCode.VALIDATION, "The photo is too large.",
                       details={"reason": RejectionReason.FILE_TOO_LARGE.value, "max_bytes": limits.max_bytes})

    existing = _by_client_id(db, job.id, worker.worker_id, body.client_upload_id)
    if existing is not None:
        return _repeat(db, storage, limits, existing, worker, body, now)

    active = db.scalar(select(func.count()).select_from(EvidenceUpload).where(
        EvidenceUpload.job_id == job.id, EvidenceUpload.status.in_(ACTIVE_STATUSES))) or 0
    if active >= limits.max_uploads_per_job:
        raise ApiError(ErrorCode.CONFLICT, "This job already has the maximum number of uploads.",
                       details={"reason": "upload_limit_reached", "max_uploads": limits.max_uploads_per_job})

    upload_id = _new_id("eup")
    upload = EvidenceUpload(
        id=upload_id, job_id=job.id, worker_id=worker.worker_id, evidence_type=body.type.value,
        client_upload_id=body.client_upload_id, status=UploadStatus.PENDING.value,
        declared_content_type=body.content_type, declared_size_bytes=body.size_bytes,
        incoming_key=incoming_key(job.id, upload_id), expires_at=now + limits.pending_ttl,
        created_at=now, updated_at=now,
    )
    # Signed first: an unreachable storage answers 503 with nothing written.
    # A signature for a row that then loses the race below is simply unused
    # (its incoming/ key belongs to no upload and is never finalised).
    signed = _sign_upload(storage, upload, limits, now)
    upload.upload_url_expires_at = signed.expires_at
    try:
        with db.begin_nested():  # a concurrent repeat of the same client_upload_id fails here
            db.add(upload)
            db.flush()
    except IntegrityError:
        winner = _by_client_id(db, job.id, worker.worker_id, body.client_upload_id)
        if winner is None:
            raise
        return _repeat(db, storage, limits, winner, worker, body, now)

    _audit(db, job_id=job.id, upload_id=upload.id, action=AuditAction.UPLOAD_INTENT_ISSUED,
           actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now,
           details={"type": body.type.value})
    return UploadIntentResponse(upload=_response(db, upload), upload_request=SignedUploadRequest.of(signed))


def _by_client_id(db: Session, job_id: str, worker_id: str, client_upload_id: str) -> EvidenceUpload | None:
    return db.scalar(select(EvidenceUpload).where(EvidenceUpload.job_id == job_id,
                                                  EvidenceUpload.worker_id == worker_id,
                                                  EvidenceUpload.client_upload_id == client_upload_id))


def _repeat(db: Session, storage: EvidenceStorage, limits: EvidenceLimits, upload: EvidenceUpload,
            worker: AuthenticatedWorker, body: UploadIntentRequest, now: datetime) -> UploadIntentResponse:
    if (upload.evidence_type, upload.declared_content_type, upload.declared_size_bytes) != (
            body.type.value, body.content_type, body.size_bytes):
        raise ApiError(ErrorCode.CONFLICT, "This upload id was already used for a different photo.",
                       details={"reason": "idempotency_conflict", "upload_id": upload.id})
    if upload.status == UploadStatus.PENDING.value and _expired(upload, now):
        _expire(db, upload, worker, now)
    if upload.status != UploadStatus.PENDING.value:
        return UploadIntentResponse(upload=_response(db, upload), upload_request=None)
    signed = _sign_upload(storage, upload, limits, now)
    previous = upload.upload_url_expires_at
    if previous is None or _aware(previous) < signed.expires_at:
        upload.upload_url_expires_at = signed.expires_at  # the raw object can be written until the latest expiry
        db.flush()
    _audit(db, job_id=upload.job_id, upload_id=upload.id, action=AuditAction.UPLOAD_INTENT_ISSUED,
           actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now,
           details={"type": upload.evidence_type, "repeat": True})
    return UploadIntentResponse(upload=_response(db, upload), upload_request=SignedUploadRequest.of(signed))


# --- Completion -----------------------------------------------------------------


FAILURE_RESPONSES = {
    "storage_unavailable": ("Evidence storage is unavailable. Please try again.", "evidence_storage_unavailable"),
    "integrity_unconfirmed": ("The stored photo could not be confirmed. Please try again.",
                              "evidence_integrity_unconfirmed"),
    "processing_failed": ("The photo could not be processed. Please try again.", "evidence_processing_failed"),
}


def _locked(db: Session, upload_id: str) -> EvidenceUpload:
    """The upload, re-read under a row lock (PostgreSQL): completions of one
    upload are serialised, so only one request finalises it and only the
    lock holder writes its evidence object."""
    return db.scalars(select(EvidenceUpload).where(EvidenceUpload.id == upload_id).with_for_update()
                      .execution_options(populate_existing=True)).one()


def _fail(db: Session, upload: EvidenceUpload, worker: AuthenticatedWorker, failure: str, now: datetime) -> ApiError:
    """A transient failure: the upload stays pending and keeps its raw
    object. The attempt is COMMITTED (the request then fails with 503)."""
    db.execute(update(EvidenceUpload)
               .where(EvidenceUpload.id == upload.id, EvidenceUpload.status == UploadStatus.PENDING.value)
               .values(completion_attempts=EvidenceUpload.completion_attempts + 1, last_failure_reason=failure,
                       updated_at=now)
               .execution_options(synchronize_session=False))
    _audit(db, job_id=upload.job_id, upload_id=upload.id, action=AuditAction.COMPLETION_FAILED,
           actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now, details={"reason": failure})
    db.commit()
    message, reason = FAILURE_RESPONSES[failure]
    return ApiError(ErrorCode.UNAVAILABLE, message, details={"reason": reason})


def complete_upload(db: Session, storage: EvidenceStorage, limits: EvidenceLimits, job_id: str, upload_id: str,
                    worker: AuthenticatedWorker, now: datetime) -> UploadResponse:
    """Server-side finalisation. Idempotent: a verified, rejected or expired
    upload is returned unchanged (a verified upload whose raw object is still
    there has it removed). 409 `upload_not_found` (still pending) when
    nothing was uploaded yet; 409 `upload_retry_limit_reached` after
    `max_completion_attempts` transient failures; 503 when storage cannot be
    read or written, the stored photo cannot be confirmed, or processing
    fails unexpectedly (fail closed: still pending, raw object kept)."""
    job = load_owned_job(db, job_id, worker)
    _owned_upload(db, job, worker, upload_id)
    upload = _locked(db, upload_id)
    if upload.status != UploadStatus.PENDING.value:
        if upload.status == UploadStatus.VERIFIED.value and upload.incoming_deleted_at is None:
            # Verified by an earlier, committed request whose raw deletion did not happen.
            delete_raw(db, storage, upload, actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now)
        return _response(db, upload)
    if _expired(upload, now):
        _expire(db, upload, worker, now)
        return _response(db, upload)
    _require_accepting_uploads(job)
    if upload.completion_attempts >= limits.max_completion_attempts:
        raise ApiError(ErrorCode.CONFLICT, "This upload failed too many times. Please take the photo again.",
                       details={"reason": "upload_retry_limit_reached", "upload_id": upload.id})

    try:
        # M10/R1: the decode slot is taken BEFORE the raw bytes are read, so a
        # request waiting for one holds no image data.
        with decode_slot():
            result = _read_and_process(db, storage, limits, upload, worker, now)
    except ImageProcessingBusy:
        # Capacity, not a failure of this upload: no attempt is counted.
        raise ApiError(ErrorCode.UNAVAILABLE, "The server is busy processing photos. Please try again shortly.",
                       details={"reason": "evidence_processing_busy"}) from None
    if isinstance(result, ImageRejected):
        return _reject(db, storage, upload, worker, result.reason, now)
    if _duplicate_of(db, upload, result.sha256, result.source_sha256) is not None:
        return _reject(db, storage, upload, worker, RejectionReason.DUPLICATE_CONTENT, now)

    # Store the processed copy and confirm it by reading it back.
    key = evidence_key(job.id, upload.id)
    try:
        storage.write(key, result.jpeg, content_type=STORED_CONTENT_TYPE)
        stored = storage.read(key, max_bytes=result.size_bytes + 1)
    except EvidenceStorageUnavailable:
        raise _fail(db, upload, worker, "storage_unavailable", now) from None
    if stored is None or hashlib.sha256(stored).hexdigest() != result.sha256:
        raise _fail(db, upload, worker, "integrity_unconfirmed", now)

    try:
        with db.begin_nested():  # a concurrent identical photo loses on the partial unique index
            verified = _move(db, upload, now, status=UploadStatus.VERIFIED.value, storage_key=key,
                             content_type=STORED_CONTENT_TYPE, size_bytes=result.size_bytes,
                             width_px=result.width_px, height_px=result.height_px, sha256=result.sha256,
                             source_sha256=result.source_sha256, source_format=result.source_format,
                             verified_at=now, last_failure_reason=None)
    except IntegrityError:
        db.refresh(upload)
        return _reject(db, storage, upload, worker, RejectionReason.DUPLICATE_CONTENT, now)
    if not verified:
        return _response(db, upload)
    _audit(db, job_id=job.id, upload_id=upload.id, action=AuditAction.UPLOAD_VERIFIED,
           actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now,
           details={"size_bytes": result.size_bytes, "width_px": result.width_px,
                    "height_px": result.height_px, "source_format": result.source_format})
    db.commit()  # durable: the processed copy is stored and confirmed, and the upload is verified
    upload = _locked(db, upload.id)  # another completion may have removed the raw object meanwhile
    if upload.incoming_deleted_at is None:
        delete_raw(db, storage, upload, actor_type=AuditActorType.WORKER, actor_id=worker.worker_id, now=now)
    return _response(db, upload)


def _read_and_process(db: Session, storage: EvidenceStorage, limits: EvidenceLimits, upload: EvidenceUpload,
                      worker: AuthenticatedWorker, now: datetime) -> ProcessedImage | ImageRejected:
    """Reads the raw object and validates/re-encodes it (caller holds a decode slot)."""
    try:
        data = storage.read(upload.incoming_key, max_bytes=limits.max_bytes + 1)
    except EvidenceStorageUnavailable:
        raise _fail(db, upload, worker, "storage_unavailable", now) from None
    if data is None:
        raise ApiError(ErrorCode.CONFLICT, "The photo has not been uploaded yet.",
                       details={"reason": "upload_not_found", "upload_id": upload.id})
    try:
        return process_image(data, declared_content_type=upload.declared_content_type, max_bytes=limits.max_bytes)
    except Exception:  # noqa: BLE001 - an unexpected decoder failure must not lose the raw object
        logger.exception("Processing upload %s failed unexpectedly.", upload.id)
        raise _fail(db, upload, worker, "processing_failed", now) from None


def _duplicate_of(db: Session, upload: EvidenceUpload, sha256: str, source_sha256: str) -> str | None:
    """U3: a verified upload of the same job with the same processed or uploaded bytes."""
    return db.scalar(select(EvidenceUpload.id).where(
        EvidenceUpload.job_id == upload.job_id, EvidenceUpload.id != upload.id,
        EvidenceUpload.status == UploadStatus.VERIFIED.value,
        or_(EvidenceUpload.sha256 == sha256, EvidenceUpload.source_sha256 == source_sha256)).limit(1))


def list_uploads(db: Session, job_id: str, worker: AuthenticatedWorker) -> list[UploadResponse]:
    job = load_owned_job(db, job_id, worker)
    rows = list(db.scalars(select(EvidenceUpload).where(EvidenceUpload.job_id == job.id,
                                                        EvidenceUpload.worker_id == worker.worker_id)
                           .order_by(EvidenceUpload.created_at, EvidenceUpload.id)).all())
    submitted = submitted_upload_ids(db, [row.id for row in rows])
    return [UploadResponse.from_row(row, submitted=row.id in submitted) for row in rows]


# --- Submission (called from app.jobs.completion.submit_evidence) ----------------


def uploads_for_submission(db: Session, job: Job, worker_id: str,
                           items: list[tuple[str, str]]) -> dict[str, EvidenceUpload]:
    """`items`: (upload_id, evidence type) pairs. 422 `invalid_evidence_upload`
    unless every upload is this job's and worker's, verified, of the declared
    type, used once in the request and not already submitted."""
    ids = [upload_id for upload_id, _ in items]
    rows = {row.id: row for row in db.scalars(select(EvidenceUpload).where(EvidenceUpload.id.in_(ids))).all()}
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    invalid = sorted({upload_id for upload_id, type_ in items
                      if (row := rows.get(upload_id)) is None or row.job_id != job.id or row.worker_id != worker_id
                      or row.status != UploadStatus.VERIFIED.value or row.deleted_at is not None
                      or row.evidence_type != type_})
    already = sorted(submitted_upload_ids(db, ids))
    if repeated or invalid or already:
        raise ApiError(ErrorCode.VALIDATION, "Some photos cannot be submitted.",
                       details={"reason": "invalid_evidence_upload", "invalid_upload_ids": invalid,
                                "repeated_upload_ids": repeated, "already_submitted_upload_ids": already})
    return rows


# --- Signed reads ----------------------------------------------------------------


def record_denied_read(db: Session, *, job_id: str, evidence_id: str | None, actor_type: AuditActorType,
                       actor_id: str, reason: DenialReason, status: int, now: datetime,
                       upload_id: str | None = None) -> None:
    """Phase 2.6: audits a signed read refused to an AUTHENTICATED principal
    of the route's role. Authorization is decided elsewhere and is unchanged:
    this only records the refusal, then the caller raises the same error.

    Always one `app.evidence.access` warning. When the requested job exists, also
    a `signed_read_denied` row on THAT job (the path's job) — committed in its
    own transaction, since the request's transaction is rolled back by the
    error. The row carries the reason code and status only: `evidence_id` is set
    only for evidence of this job, never for another job's evidence, and nothing
    about any other job is recorded. A failure to write the row is logged and
    never changes the response (the read stays refused)."""
    access_logger.warning("Signed read denied: actor=%s:%s job=%r evidence=%r reason=%s status=%s",
                          actor_type.value, actor_id, job_id, evidence_id, reason.value, status)
    if reason is DenialReason.JOB_NOT_FOUND:
        return  # the audit table references jobs: an unknown job id has no row to attach to
    try:
        with Session(bind=db.get_bind()) as audit, audit.begin():
            audit.add(EvidenceAccessLog(job_id=job_id, upload_id=upload_id, evidence_id=evidence_id,
                                        action=AuditAction.SIGNED_READ_DENIED.value, actor_type=actor_type.value,
                                        actor_id=actor_id, created_at=now,
                                        details={"reason": reason.value, "status": status}))
    except Exception:  # noqa: BLE001 - auditing must never turn a refusal into anything else
        access_logger.exception("Could not record a denied signed read: actor=%s:%s job=%r reason=%s",
                                actor_type.value, actor_id, job_id, reason.value)


def issue_signed_read(db: Session, storage: EvidenceStorage, limits: EvidenceLimits, job: Job, evidence_id: str,
                      *, actor_type: AuditActorType, actor_id: str, now: datetime) -> EvidenceAccessResponse:
    """A short-lived signed GET for one verified evidence item of `job`. The
    caller has already authorised the principal for the job. 404 for evidence
    of another job; 409 `evidence_not_viewable` for a legacy reference (e.g.
    `mock://`) or an upload that is not verified. Every issuance is audited."""
    evidence = db.get(JobEvidence, evidence_id)
    if evidence is None or evidence.job_id != job.id:
        # Evidence of another job is indistinguishable from none: nothing about it is recorded.
        record_denied_read(db, job_id=job.id, evidence_id=None, actor_type=actor_type, actor_id=actor_id,
                           reason=DenialReason.EVIDENCE_NOT_FOUND, status=404, now=now)
        raise ApiError(ErrorCode.NOT_FOUND, "Evidence not found.")
    upload = db.get(EvidenceUpload, evidence.evidence_upload_id) if evidence.evidence_upload_id else None
    if not upload_backs_evidence(upload, evidence):
        record_denied_read(db, job_id=job.id, evidence_id=evidence.id, actor_type=actor_type, actor_id=actor_id,
                           reason=DenialReason.EVIDENCE_NOT_VIEWABLE, status=409, now=now,
                           upload_id=upload.id if upload is not None else None)
        raise ApiError(ErrorCode.CONFLICT, "This evidence has no stored photo.",
                       details={"reason": "evidence_not_viewable"})
    assert upload is not None and upload.storage_key is not None
    expires_at = now + limits.read_url_ttl
    try:
        url = storage.signed_read(upload.storage_key, expires_at=expires_at, filename=f"{evidence.id}.jpg",
                                  content_type=STORED_CONTENT_TYPE)
    except EvidenceStorageUnavailable:
        raise storage_unavailable() from None
    _audit(db, job_id=job.id, upload_id=upload.id, evidence_id=evidence.id, action=AuditAction.SIGNED_READ_ISSUED,
           actor_type=actor_type, actor_id=actor_id, now=now,
           details={"ttl_seconds": int(limits.read_url_ttl.total_seconds())})
    return EvidenceAccessResponse(url=url, expires_at=expires_at, content_type=STORED_CONTENT_TYPE)
