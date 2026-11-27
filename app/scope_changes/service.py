"""Phase 2.8D: scope-change MVP — rules (see `app/scope_changes/models.py`).

Worker (the authenticated worker; never taken from the body):
- request a change on a job ASSIGNED to them (404 unknown job, 403 another
  worker's job) while the job is in `REQUEST_WINDOW` (409
  `job_not_accepting_scope_changes` otherwise; nothing written);
- read their own requests (another worker's: 404), with the decision and
  its reason, never a staff identity.

Operations: the queue, any request with its audit history, and the ONE
decision (`pending` -> `approved` | `rejected`; a rejection needs a reason).
The decision is a compare-and-set on `pending`: of two concurrent
decisions exactly one is written; the other is 409 `already_decided` and
writes nothing.

Creating is idempotent per worker (`Idempotency-Key`). Nothing here reads
the job for change or writes it: no price, schedule, assignment, status,
dispatch or job event."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.identity import AuthenticatedWorker
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.transitions import load_owned_job
from app.scope_changes.models import (
    DECISIONS, REQUEST_WINDOW, ScopeChange, ScopeChangeActorType, ScopeChangeEvent, ScopeChangeEventType,
    ScopeChangePriority, ScopeChangeStatus, ScopeChangeType,
)

KEY_REUSED_MESSAGE = "This idempotency key was used for a different request."


@dataclass(frozen=True)
class Actor:
    actor_type: ScopeChangeActorType
    actor_id: str


def _fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _event(db: Session, change: ScopeChange, event_type: ScopeChangeEventType, actor: Actor, now: datetime, *,
           from_status: str | None = None, to_status: str | None = None,
           details: dict[str, Any] | None = None) -> None:
    db.add(ScopeChangeEvent(scope_change_id=change.id, event_type=event_type.value, from_status=from_status,
                            to_status=to_status, actor_type=actor.actor_type.value, actor_id=actor.actor_id,
                            details=details, created_at=now))


def _by_key(db: Session, worker_id: str, key: str) -> ScopeChange | None:
    return db.scalar(select(ScopeChange).where(ScopeChange.worker_id == worker_id, ScopeChange.idempotency_key == key))


def _replay(change: ScopeChange, request_fingerprint: str, key: str) -> ScopeChange:
    if change.request_fingerprint != request_fingerprint:
        raise ApiError(ErrorCode.CONFLICT, KEY_REUSED_MESSAGE, details={"idempotency_key": key})
    return change


def request_scope_change(db: Session, worker: AuthenticatedWorker, key: str, *, job_id: str,
                         change_type: ScopeChangeType, priority: ScopeChangePriority, title: str, description: str,
                         requested_scope: str, requested_quantity: int | None,
                         now: datetime) -> tuple[ScopeChange, bool]:
    """(request, created). A replay is answered first, so a retry after the
    job moved on still returns the original request."""
    request_fingerprint = _fingerprint({
        "job_id": job_id, "change_type": change_type.value, "priority": priority.value, "title": title,
        "description": description, "requested_scope": requested_scope, "requested_quantity": requested_quantity})
    existing = _by_key(db, worker.worker_id, key)
    if existing is not None:
        return _replay(existing, request_fingerprint, key), False
    job = load_owned_job(db, job_id, worker)  # 404 unknown, 403 another worker's job
    if JobStatus(job.status) not in REQUEST_WINDOW:
        raise ApiError(ErrorCode.CONFLICT, "Scope changes can be requested on site, before evidence is submitted.",
                       details={"reason": "job_not_accepting_scope_changes", "job_status": job.status,
                                "allowed_statuses": sorted(s.value for s in REQUEST_WINDOW)})
    change = ScopeChange(
        id=f"scc-{uuid4().hex}", worker_id=worker.worker_id, job_id=job.id, change_type=change_type.value,
        priority=priority.value, status=ScopeChangeStatus.PENDING.value, title=title, description=description,
        original_scope=job.package_name[:200], requested_scope=requested_scope, requested_quantity=requested_quantity,
        idempotency_key=key, request_fingerprint=request_fingerprint, created_at=now, updated_at=now)
    try:
        with db.begin_nested():  # a concurrent duplicate key fails here, on the unique constraint
            db.add(change)
            db.flush()
            _event(db, change, ScopeChangeEventType.REQUESTED,
                   Actor(ScopeChangeActorType.WORKER, worker.worker_id), now, details={"job_status": job.status})
            db.flush()
    except IntegrityError:
        winner = _by_key(db, worker.worker_id, key)
        if winner is None:
            raise
        return _replay(winner, request_fingerprint, key), False
    return change, True


def worker_scope_change(db: Session, worker: AuthenticatedWorker, change_id: str) -> ScopeChange:
    change = db.get(ScopeChange, change_id)
    if change is None or change.worker_id != worker.worker_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Scope change not found.")  # another worker's: not disclosed
    return change


def worker_scope_changes(db: Session, worker: AuthenticatedWorker, limit: int, offset: int,
                         job_id: str | None = None) -> tuple[list[ScopeChange], int]:
    query = select(ScopeChange).where(ScopeChange.worker_id == worker.worker_id)
    if job_id is not None:
        query = query.where(ScopeChange.job_id == job_id)
    return _page(db, query, limit, offset)


def events_for(db: Session, change_id: str) -> list[ScopeChangeEvent]:
    return list(db.scalars(select(ScopeChangeEvent).where(ScopeChangeEvent.scope_change_id == change_id)
                           .order_by(ScopeChangeEvent.id)))


# --- Operations ----------------------------------------------------------------------------------------------


def _page(db: Session, query: Any, limit: int, offset: int) -> tuple[list[ScopeChange], int]:
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(ScopeChange.created_at.desc(), ScopeChange.id.desc()).limit(limit).offset(offset))
    return list(rows), total


def load_scope_change(db: Session, change_id: str) -> ScopeChange:
    change = db.get(ScopeChange, change_id)
    if change is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Scope change not found.")
    return change


def scope_change_queue(db: Session, *, status: ScopeChangeStatus | None, job_id: str | None, limit: int,
                       offset: int) -> tuple[list[ScopeChange], int]:
    """Newest first; filters only narrow the list."""
    query = select(ScopeChange)
    if status is not None:
        query = query.where(ScopeChange.status == status.value)
    if job_id is not None:
        query = query.where(ScopeChange.job_id == job_id)
    return _page(db, query, limit, offset)


def decide(db: Session, change: ScopeChange, decision: ScopeChangeStatus, reason: str | None, actor: Actor,
           now: datetime) -> ScopeChange:
    """The one Operations decision. 422 for a rejection without a reason;
    409 `already_decided` (nothing written) when a decision exists — also for
    a decision that loses a concurrent race."""
    if decision not in DECISIONS:
        raise ApiError(ErrorCode.VALIDATION, "A decision is approved or rejected.")
    if decision is ScopeChangeStatus.REJECTED and not reason:
        raise ApiError(ErrorCode.VALIDATION, "A rejection needs a reason.",
                       details={"reason": "rejection_reason_required"})
    decided = db.execute(
        update(ScopeChange)
        .where(ScopeChange.id == change.id, ScopeChange.status == ScopeChangeStatus.PENDING.value)
        .values(status=decision.value, decided_at=now, decision_reason=reason, updated_at=now)
        .execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    if decided != 1:
        raise ApiError(ErrorCode.CONFLICT, "This request has already been decided.",
                       details={"reason": "already_decided"})
    db.refresh(change)
    _event(db, change, ScopeChangeEventType.DECIDED, actor, now, from_status=ScopeChangeStatus.PENDING.value,
           to_status=decision.value, details={"reason": reason} if reason else None)
    db.flush()
    return change
