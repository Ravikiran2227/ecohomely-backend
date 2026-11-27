"""Phase 2.5B: verification of persisted evidence (U2) and the daily
integrity check.

`PersistedEvidenceVerifier.is_verifiable` accepts a submitted evidence item
only when ALL hold:

1. it links a server-created upload (`job_evidence.evidence_upload_id`) and
   its reference is exactly `evidence:<upload id>`;
2. the upload is `verified` and not deleted, belongs to the same job and
   worker, and its storage key is the server's `evidence/{job}/{upload}.jpg`;
3. the object is READ BACK from storage now and its size and SHA-256 equal
   the values the server recorded when it processed the image.

A database status alone never passes: step 3 always runs. If storage cannot
be reached, `EvidenceStorageUnavailable` propagates and the caller fails
closed (`require_verifiable_evidence` → 503, nothing written). Placeholder
references (`mock://`) are refused before this verifier is asked
(`app/reclean/evidence.py`).

`verifies_real_evidence` is the storage adapter's `is_real`: a test double
can exercise this code, but can never make production treat evidence as
real (`create_app` also refuses non-real storage in production)."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.evidence.models import EvidenceUpload, UploadStatus
from app.evidence.storage import EvidenceStorage, EvidenceStorageUnavailable, evidence_key
from app.jobs.completion_models import JobEvidence

UPLOAD_REFERENCE_PREFIX = "evidence:"


def upload_reference(upload_id: str) -> str:
    return f"{UPLOAD_REFERENCE_PREFIX}{upload_id}"


def object_matches_record(storage: EvidenceStorage, upload: EvidenceUpload) -> bool:
    """Reads the stored object and compares it with what the server recorded.
    Raises `EvidenceStorageUnavailable` when storage cannot answer."""
    if upload.storage_key is None or upload.size_bytes is None or upload.sha256 is None:
        return False
    data = storage.read(upload.storage_key, max_bytes=upload.size_bytes + 1)
    if data is None or len(data) != upload.size_bytes:
        return False
    return hashlib.sha256(data).hexdigest() == upload.sha256


def upload_backs_evidence(upload: EvidenceUpload | None, evidence: JobEvidence) -> bool:
    """The database half of the check (never sufficient on its own)."""
    return (upload is not None
            and evidence.reference == upload_reference(upload.id)
            and upload.status == UploadStatus.VERIFIED.value
            and upload.deleted_at is None
            and upload.job_id == evidence.job_id
            and upload.worker_id == evidence.worker_id
            and upload.evidence_type == evidence.evidence_type
            and upload.storage_key == evidence_key(upload.job_id, upload.id))


class PersistedEvidenceVerifier:
    def __init__(self, storage: EvidenceStorage) -> None:
        self._storage = storage

    @property
    def verifies_real_evidence(self) -> bool:
        return bool(self._storage.is_real)

    def is_verifiable(self, evidence: JobEvidence) -> bool:
        if evidence.evidence_upload_id is None:
            return False
        db = object_session(evidence)
        if db is None:
            return False
        upload = db.get(EvidenceUpload, evidence.evidence_upload_id)
        if not upload_backs_evidence(upload, evidence):
            return False
        assert upload is not None
        return object_matches_record(self._storage, upload)


@dataclass
class IntegrityReport:
    checked: int = 0
    mismatched_upload_ids: list[str] = field(default_factory=list)
    storage_unavailable: bool = False
    # The last upload compared: pass it as `after_id` to continue.
    last_checked_id: str | None = None
    # Phase 2.7.1: every verified object after `after_id` was compared (no
    # outage, no time stop, fewer than `limit` left): a full pass is complete.
    reached_end: bool = False


def integrity_check(db: Session, storage: EvidenceStorage, *, limit: int = 1000,
                    after_id: str | None = None,
                    keep_going: Callable[[], bool] | None = None) -> IntegrityReport:
    """The daily integrity check (design; not scheduled in Phase 2.5B).

    READ-ONLY: re-reads verified objects in id order (resumable with
    `after_id`) and reports any whose bytes no longer match the recorded
    size/hash. It changes no status and deletes nothing; a mismatch is for
    Operations to investigate, and such evidence already cannot pass review
    because the verifier performs the same comparison. Stops at the first
    storage outage and reports it (fail closed: nothing is assumed intact).

    `last_checked_id` only ever names an object that WAS compared, so resuming
    after it never skips one; `keep_going` (Phase 2.7.1) is asked before each
    object and stops the run cleanly."""
    report = IntegrityReport()
    fetched, stopped = 0, False
    query = select(EvidenceUpload).where(EvidenceUpload.status == UploadStatus.VERIFIED.value,
                                         EvidenceUpload.deleted_at.is_(None))
    if after_id is not None:
        query = query.where(EvidenceUpload.id > after_id)
    for upload in db.scalars(query.order_by(EvidenceUpload.id).limit(limit)):
        fetched += 1
        if keep_going is not None and not keep_going():
            stopped = True
            break
        try:
            intact = object_matches_record(storage, upload)
        except EvidenceStorageUnavailable:
            report.storage_unavailable = True
            stopped = True
            break
        report.checked += 1
        report.last_checked_id = upload.id
        if not intact:
            report.mismatched_upload_ids.append(upload.id)
    report.reached_end = not stopped and fetched < limit
    return report
