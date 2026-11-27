"""Phase 2.5C: bounded cleanup of RAW uploads in the private holding area.

`cleanup_raw_uploads` is NOT scheduled in this phase (no job runs it). It
touches only `incoming/{job}/{upload}` objects — never `evidence/…`
objects, which the storage adapter refuses to delete anyway — and only for
uploads whose final state is committed:

1. pending uploads past `expires_at` become `expired` (system audit);
2. a raw object is deleted when
   - the upload is `verified` and its raw object was never deleted (the
     deletion after finalisation failed or the request ended first), or
   - the upload is `rejected` / `expired` and its quarantine has passed
     (`EVIDENCE_QUARANTINE_HOURS` since it became terminal) and its last
     signed upload link has expired, or
   - it was deleted before its last signed upload link expired (the client
     could have written it again): after that expiry it is checked once and
     deleted again only if it exists.

Pending uploads keep their raw object (the only copy) until they expire.
Work is bounded per run (`batch`) and stops at the first storage outage.
Each deletion is committed with its audit row (`incoming_deleted`, system).
A row whose raw key is not its own `incoming/{job}/{upload}` is refused
(reported, never deleted).

`azure_lifecycle_policy` is the matching Azure Storage lifecycle rule — a
BACKSTOP for raw objects only (`<container>/incoming/`), longer than the
longest time the application itself keeps a raw object, so Azure never
removes a raw object the application still needs; `check_azure_lifecycle_policy`
refuses any rule that could reach verified evidence or is too short."""

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.evidence.models import AuditAction, AuditActorType, EvidenceUpload, UploadStatus
from app.evidence.service import EvidenceLimits, _audit, _locked, _move, delete_raw
from app.evidence.storage import EvidenceStorage, EvidenceStorageUnavailable, incoming_key

TERMINAL_STATUSES = (UploadStatus.REJECTED.value, UploadStatus.EXPIRED.value)


@dataclass
class RawCleanupReport:
    expired: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)  # raw key not this upload's holding-area object
    storage_unavailable: bool = False
    # Phase 2.6: work may remain (a full batch, or the run stopped at its time budget): run again.
    more_due: bool = False


def _due(now: datetime, limits: EvidenceLimits):  # type: ignore[no-untyped-def]
    url_expired = or_(EvidenceUpload.upload_url_expires_at.is_(None), EvidenceUpload.upload_url_expires_at <= now)
    never_deleted = EvidenceUpload.incoming_deleted_at.is_(None)
    return or_(
        and_(never_deleted, EvidenceUpload.status == UploadStatus.VERIFIED.value),
        and_(never_deleted, EvidenceUpload.status.in_(TERMINAL_STATUSES),
             EvidenceUpload.updated_at <= now - limits.quarantine, url_expired),
        and_(EvidenceUpload.incoming_deleted_at.is_not(None), EvidenceUpload.upload_url_expires_at.is_not(None),
             EvidenceUpload.incoming_deleted_at < EvidenceUpload.upload_url_expires_at,
             EvidenceUpload.upload_url_expires_at <= now),
    )


def cleanup_raw_uploads(db: Session, storage: EvidenceStorage, *, now: datetime, limits: EvidenceLimits,
                        batch: int = 200, keep_going: Callable[[], bool] | None = None) -> RawCleanupReport:
    """`keep_going` (Phase 2.6) is asked before each deletion; once it answers
    False the run stops cleanly (each deletion is already committed) and
    reports `more_due`. Running again is always safe: every step re-checks
    the row's committed state."""
    report = RawCleanupReport()
    stale = db.scalars(select(EvidenceUpload)
                       .where(EvidenceUpload.status == UploadStatus.PENDING.value, EvidenceUpload.expires_at <= now)
                       .order_by(EvidenceUpload.id).limit(batch)).all()
    for upload in stale:
        if _move(db, upload, now, status=UploadStatus.EXPIRED.value):
            _audit(db, job_id=upload.job_id, upload_id=upload.id, action=AuditAction.UPLOAD_EXPIRED,
                   actor_type=AuditActorType.SYSTEM, actor_id=None, now=now)
            report.expired.append(upload.id)
    db.commit()

    due = db.scalars(select(EvidenceUpload).where(_due(now, limits))
                     .order_by(EvidenceUpload.id).limit(batch)).all()
    report.more_due = len(stale) == batch or len(due) == batch
    for candidate in due:
        if keep_going is not None and not keep_going():
            report.more_due = True
            break
        snapshot = (candidate.status, candidate.incoming_deleted_at)
        upload = _locked(db, candidate.id)  # a completion may have handled it since the query
        if (upload.status, upload.incoming_deleted_at) != snapshot:
            db.commit()
            continue
        if upload.incoming_deleted_at is not None:
            # Deleted before its link expired: delete again only if it was written again.
            try:
                rewritten = storage.head(incoming_key(upload.job_id, upload.id)) is not None
            except EvidenceStorageUnavailable:
                report.storage_unavailable = True
                break
            if not rewritten:
                upload.incoming_deleted_at = now  # checked after the link expired: nothing to do again
                db.commit()
                continue
        if upload.incoming_key != incoming_key(upload.job_id, upload.id):
            report.refused.append(upload.id)  # never delete anything but the upload's own raw object
            db.commit()
            continue
        if not delete_raw(db, storage, upload, actor_type=AuditActorType.SYSTEM, actor_id=None, now=now):
            report.storage_unavailable = True
            break
        db.commit()
        report.deleted.append(upload.id)
    return report


# --- Azure lifecycle backstop -----------------------------------------------------------------------------------

BACKSTOP_MARGIN = timedelta(days=3)
BACKSTOP_RULE_SUFFIX = "raw-uploads-backstop"  # rule name: "<container>-raw-uploads-backstop"


def raw_retention_upper_bound(limits: EvidenceLimits) -> timedelta:
    """The longest the application keeps a raw object: a pending upload for
    its whole TTL (re-signing can extend the link to its end), then the
    quarantine after it expires."""
    return limits.pending_ttl + limits.upload_url_ttl + limits.quarantine


def backstop_days(limits: EvidenceLimits) -> int:
    return math.ceil((raw_retention_upper_bound(limits) + BACKSTOP_MARGIN) / timedelta(days=1))


def azure_lifecycle_policy(container: str, limits: EvidenceLimits) -> dict[str, Any]:
    """The Azure Storage management policy for the evidence account: deletes
    RAW blobs only, by creation time (raw blobs are never modified)."""
    return {"rules": [{
        "enabled": True,
        "name": f"{container}-{BACKSTOP_RULE_SUFFIX}",  # unique per container in one account policy
        "type": "Lifecycle",
        "definition": {
            "filters": {"blobTypes": ["blockBlob"], "prefixMatch": [f"{container}/incoming/"]},
            "actions": {"baseBlob": {"delete": {"daysAfterCreationGreaterThan": backstop_days(limits)}}},
        },
    }]}


def check_azure_lifecycle_policy(policy: dict[str, Any], container: str | tuple[str, ...],
                                 limits: EvidenceLimits) -> None:
    """Raises ValueError unless every rule deletes only `<container>/incoming/`
    blobs (of one of the evidence containers in the account) and waits longer
    than the application keeps a raw object."""
    containers = (container,) if isinstance(container, str) else container
    allowed = tuple(f"{c}/incoming/" for c in containers)
    minimum = math.ceil(raw_retention_upper_bound(limits) / timedelta(days=1))
    for rule in policy.get("rules", []):
        definition = rule.get("definition", {})
        prefixes = definition.get("filters", {}).get("prefixMatch") or []
        if not prefixes or any(not p.startswith(allowed) for p in prefixes):
            raise ValueError(f"Lifecycle rule {rule.get('name')!r} could reach blobs outside "
                             f"{', '.join(allowed)}.")
        actions = definition.get("actions", {})
        if set(actions) - {"baseBlob"}:
            raise ValueError(f"Lifecycle rule {rule.get('name')!r} may only act on base raw blobs.")
        for action in actions.get("baseBlob", {}).values():
            for condition, days in action.items():
                if condition not in ("daysAfterCreationGreaterThan", "daysAfterModificationGreaterThan"):
                    raise ValueError(f"Lifecycle rule {rule.get('name')!r} uses an unsupported condition.")
                if days <= minimum:
                    raise ValueError(f"Lifecycle rule {rule.get('name')!r} deletes raw blobs after {days} days; "
                                     f"the application keeps them up to {minimum} days.")
