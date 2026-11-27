"""T-M2b (E-04, handover 10H): KYC upload intents, validation, encryption hook, retention and purge.

Flow (Partner app): `POST /worker/applications/me/uploads` (intent: document type, content type, size) ->
`PUT .../uploads/{id}/content` (the bytes; local development adapter only) -> `POST .../uploads/{id}/complete`
(validation: size, type by magic bytes, SHA-256; encryption hook; retention date) -> `PUT .../documents/{doc_type}` with
`upload_id` (E-04: the reviewed document is bound to that exact file).

Nothing here logs file contents, hashes of personal data or storage paths. All limits are configuration (`KycPolicy`)."""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.kyc.models import KycUpload, KycUploadStatus
from app.kyc.storage import KycEncryptor, KycStorage, KycStorageUnavailable, incoming_key, stored_key
from app.onboarding.models import ApplicationStatus, DocumentType, WorkerApplication

MAGIC = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n", "application/pdf": b"%PDF-"}
PHOTO_TYPES = ("image/jpeg", "image/png")
OPEN = (ApplicationStatus.SUBMITTED.value, ApplicationStatus.UNDER_REVIEW.value)


@dataclass(frozen=True)
class KycPolicy:
    max_bytes: int
    retention_days: int
    pending_ttl_minutes: int = 60
    max_uploads_per_application: int = 20


def _invalid(message: str, reason: str, **details: object) -> ApiError:
    return ApiError(ErrorCode.VALIDATION, message, details={"reason": reason, **details})


def _aware(value: datetime) -> datetime:
    from datetime import UTC

    return value if value.tzinfo else value.replace(tzinfo=UTC)


def create_intent(db: Session, application: WorkerApplication, doc_type: DocumentType, content_type: str,
                  size_bytes: int, now: datetime, policy: KycPolicy) -> KycUpload:
    if application.status not in OPEN:
        raise ApiError(ErrorCode.CONFLICT, "This application is already decided.",
                       details={"reason": "application_decided", "status": application.status})
    if content_type not in MAGIC or (doc_type is DocumentType.PHOTO and content_type not in PHOTO_TYPES):
        raise _invalid("This file type is not accepted for this document.", "content_type_not_allowed",
                       allowed=list(PHOTO_TYPES if doc_type is DocumentType.PHOTO else MAGIC))
    if size_bytes < 1 or size_bytes > policy.max_bytes:
        raise _invalid("The file size is not accepted.", "size_not_allowed", max_bytes=policy.max_bytes)
    count = db.scalar(select(func.count()).select_from(KycUpload).where(KycUpload.application_id == application.id))
    if (count or 0) >= policy.max_uploads_per_application:
        raise ApiError(ErrorCode.CONFLICT, "Too many uploads for this application.",
                       details={"reason": "upload_limit_reached"})
    upload_id = f"kup-{uuid4().hex}"
    upload = KycUpload(
        id=upload_id, application_id=application.id, doc_type=doc_type.value, status=KycUploadStatus.PENDING.value,
        declared_content_type=content_type, declared_size_bytes=size_bytes,
        storage_key=incoming_key(application.id, upload_id), encrypted=False, created_at=now,
        expires_at=now + timedelta(minutes=policy.pending_ttl_minutes))
    db.add(upload)
    db.flush()
    return upload


def load_owned(db: Session, application: WorkerApplication, upload_id: str) -> KycUpload:
    upload = db.get(KycUpload, upload_id)
    if upload is None or upload.application_id != application.id:  # another applicant's upload looks like a missing one
        raise ApiError(ErrorCode.NOT_FOUND, "Upload not found.")
    return upload


def _reject(db: Session, storage: KycStorage, upload: KycUpload, reason: str, message: str) -> ApiError:
    upload.status, upload.rejected_reason = KycUploadStatus.REJECTED.value, reason
    try:
        storage.delete(upload.storage_key)
    except KycStorageUnavailable:
        pass
    db.commit()  # the rejection is kept although the request answers an error
    return _invalid(message, reason)


def _require_pending(upload: KycUpload, now: datetime) -> None:
    if upload.status != KycUploadStatus.PENDING.value:
        raise ApiError(ErrorCode.CONFLICT, f"This upload is already {upload.status}.",
                       details={"reason": "upload_not_pending", "status": upload.status})
    if _aware(upload.expires_at) <= _aware(now):
        raise ApiError(ErrorCode.CONFLICT, "This upload intent has expired; create a new one.",
                       details={"reason": "upload_expired"})


def receive_content(db: Session, storage: KycStorage, upload: KycUpload, data: bytes, now: datetime) -> KycUpload:
    """The bytes of a pending upload go to the incoming area (unvalidated until `complete`)."""
    _require_pending(upload, now)
    if len(data) != upload.declared_size_bytes:
        raise _reject(db, storage, upload, "size_mismatch", "The file size differs from the declared size.")
    try:
        storage.write(upload.storage_key, data)
    except KycStorageUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "KYC storage is unavailable.",
                       details={"reason": "kyc_storage_unavailable"}) from None
    return upload


def complete(db: Session, storage: KycStorage, encryptor: KycEncryptor, upload: KycUpload, now: datetime,
             policy: KycPolicy, client_sha256: str | None = None) -> KycUpload:
    """Validate the incoming object, encrypt it through the hook, store it, set the retention date."""
    _require_pending(upload, now)
    try:
        data = storage.read(upload.storage_key, max_bytes=policy.max_bytes)
    except KycStorageUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "KYC storage is unavailable.",
                       details={"reason": "kyc_storage_unavailable"}) from None
    if data is None:
        raise ApiError(ErrorCode.CONFLICT, "No content was uploaded yet.", details={"reason": "content_missing"})
    if len(data) != upload.declared_size_bytes:
        raise _reject(db, storage, upload, "size_mismatch", "The file size differs from the declared size.")
    if not data.startswith(MAGIC[upload.declared_content_type]):
        raise _reject(db, storage, upload, "content_type_mismatch", "The file is not of the declared type.")
    digest = hashlib.sha256(data).hexdigest()
    if client_sha256 is not None and client_sha256.lower() != digest:
        raise _reject(db, storage, upload, "hash_mismatch", "The file hash differs from the declared hash.")
    final_key = stored_key(upload.application_id, upload.id)
    try:
        storage.write(final_key, encryptor.encrypt(data, associated_data=final_key.encode()))
        storage.delete(upload.storage_key)
    except KycStorageUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "KYC storage is unavailable.",
                       details={"reason": "kyc_storage_unavailable"}) from None
    upload.storage_key, upload.content_type, upload.size_bytes, upload.sha256 = (
        final_key, upload.declared_content_type, len(data), digest)
    upload.encrypted = bool(encryptor.is_real or encryptor.name != "none")
    upload.status, upload.verified_at = KycUploadStatus.VERIFIED.value, now
    upload.retain_until = now + timedelta(days=policy.retention_days)
    db.flush()
    return upload


def read_file(storage: KycStorage, encryptor: KycEncryptor, upload: KycUpload, *, max_bytes: int) -> bytes:
    """The decrypted file of a verified upload (staff review, E-41). Callers audit every read."""
    if upload.status != KycUploadStatus.VERIFIED.value:
        raise ApiError(ErrorCode.NOT_FOUND, "File not available.", details={"reason": "file_not_available"})
    try:
        stored = storage.read(upload.storage_key, max_bytes=max_bytes)
    except KycStorageUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "KYC storage is unavailable.",
                       details={"reason": "kyc_storage_unavailable"}) from None
    if stored is None:
        raise ApiError(ErrorCode.NOT_FOUND, "File not available.", details={"reason": "file_not_available"})
    return encryptor.decrypt(stored, associated_data=upload.storage_key.encode())


def verified_upload_for(db: Session, application: WorkerApplication, doc_type: DocumentType,
                        upload_id: str) -> KycUpload:
    """E-04: the upload must be this application's, of this document type, and verified (422 `upload_not_verified`)."""
    upload = db.get(KycUpload, upload_id)
    if (upload is None or upload.application_id != application.id or upload.doc_type != doc_type.value
            or upload.status != KycUploadStatus.VERIFIED.value):
        raise ApiError(ErrorCode.VALIDATION, "The upload is not a verified KYC upload of this application.",
                       details={"reason": "upload_not_verified", "doc_type": doc_type.value})
    return upload


def purge_expired(db: Session, storage: KycStorage, now: datetime) -> int:
    """Remove the objects of verified/rejected uploads past their retention date and lapsed pending uploads; the rows
    stay (status `deleted`) as the audit record. Returns the number purged. Idempotent."""
    rows = db.scalars(select(KycUpload).where(
        KycUpload.status != KycUploadStatus.DELETED.value,
        (KycUpload.retain_until <= now) | ((KycUpload.status == KycUploadStatus.PENDING.value)
                                           & (KycUpload.expires_at <= now)))).all()
    for upload in rows:
        storage.delete(upload.storage_key)
        upload.status, upload.deleted_at = KycUploadStatus.DELETED.value, now
    db.flush()
    return len(rows)
