"""Phase 2.8C: incident management MVP — rules (see `app/incidents/models.py`).

Worker (the authenticated worker; the worker id is never taken from the body):
- report an incident on a job ASSIGNED to them (404 unknown job, 403
  another worker's job — as for every job action), status `reported`;
- read their own incidents (another worker's: 404), add notes to them;
- see their own notes and the status history, never Operations' notes or
  staff identities.

Operations (staff `operations` grant): the queue, any incident with all
notes and the full audit history, notes, and the approved status change
(`ALLOWED_TRANSITIONS`, compare-and-set: a lost race writes nothing).

Every create is idempotent per author (`Idempotency-Key`): the same key and
body return the original; another body under the key is 409. Nothing here
reads or writes the job's status, events, offers or assignment."""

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
from app.incidents.models import (
    ALLOWED_TRANSITIONS, Incident, IncidentActorType, IncidentEvent, IncidentEventType, IncidentNote,
    IncidentSeverity, IncidentStatus, IncidentType,
)
from app.jobs.transitions import load_owned_job

KEY_REUSED_MESSAGE = "This idempotency key was used for a different request."


@dataclass(frozen=True)
class Actor:
    actor_type: IncidentActorType
    actor_id: str


def _fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _event(db: Session, incident: Incident, event_type: IncidentEventType, actor: Actor, now: datetime, *,
           from_status: str | None = None, to_status: str | None = None, note_id: str | None = None,
           details: dict[str, Any] | None = None) -> None:
    db.add(IncidentEvent(incident_id=incident.id, event_type=event_type.value, from_status=from_status,
                         to_status=to_status, actor_type=actor.actor_type.value, actor_id=actor.actor_id,
                         note_id=note_id, details=details, created_at=now))


# --- Worker --------------------------------------------------------------------------------------------------


def _by_key(db: Session, worker_id: str, key: str) -> Incident | None:
    return db.scalar(select(Incident).where(Incident.worker_id == worker_id, Incident.idempotency_key == key))


def _replay(incident: Incident, request_fingerprint: str, key: str) -> Incident:
    if incident.request_fingerprint != request_fingerprint:
        raise ApiError(ErrorCode.CONFLICT, KEY_REUSED_MESSAGE, details={"idempotency_key": key})
    return incident


def report_incident(db: Session, worker: AuthenticatedWorker, key: str, *, job_id: str,
                    incident_type: IncidentType, severity: IncidentSeverity, title: str, description: str,
                    now: datetime) -> tuple[Incident, bool]:
    """(incident, created). A replay is answered before any other check, so a
    retry after the job moved on still returns the original report."""
    request_fingerprint = _fingerprint({"job_id": job_id, "incident_type": incident_type.value,
                                        "severity": severity.value, "title": title, "description": description})
    existing = _by_key(db, worker.worker_id, key)
    if existing is not None:
        return _replay(existing, request_fingerprint, key), False
    job = load_owned_job(db, job_id, worker)  # 404 unknown, 403 another worker's job
    incident = Incident(id=f"inc-{uuid4().hex}", worker_id=worker.worker_id, job_id=job.id,
                        incident_type=incident_type.value, severity=severity.value,
                        status=IncidentStatus.REPORTED.value, title=title, description=description,
                        idempotency_key=key, request_fingerprint=request_fingerprint, created_at=now,
                        updated_at=now)
    try:
        with db.begin_nested():  # a concurrent duplicate key fails here, on the unique constraint
            db.add(incident)
            db.flush()
            _event(db, incident, IncidentEventType.REPORTED, Actor(IncidentActorType.WORKER, worker.worker_id), now,
                   to_status=None, details={"severity": severity.value})
            db.flush()
    except IntegrityError:
        winner = _by_key(db, worker.worker_id, key)
        if winner is None:
            raise
        return _replay(winner, request_fingerprint, key), False
    return incident, True


def worker_incident(db: Session, worker: AuthenticatedWorker, incident_id: str) -> Incident:
    incident = db.get(Incident, incident_id)
    if incident is None or incident.worker_id != worker.worker_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Incident not found.")  # another worker's: not disclosed
    return incident


def worker_incidents(db: Session, worker: AuthenticatedWorker, limit: int, offset: int) -> tuple[list[Incident], int]:
    query = select(Incident).where(Incident.worker_id == worker.worker_id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(Incident.created_at.desc(), Incident.id.desc()).limit(limit).offset(offset))
    return list(rows), total


# --- Notes (both realms) -------------------------------------------------------------------------------------


def add_note(db: Session, incident: Incident, actor: Actor, key: str, body: str,
             now: datetime) -> tuple[IncidentNote, bool]:
    request_fingerprint = _fingerprint({"body": body})

    def existing() -> IncidentNote | None:
        return db.scalar(select(IncidentNote).where(
            IncidentNote.incident_id == incident.id, IncidentNote.author_type == actor.actor_type.value,
            IncidentNote.author_id == actor.actor_id, IncidentNote.idempotency_key == key))

    def replay(note: IncidentNote) -> IncidentNote:
        if note.request_fingerprint != request_fingerprint:
            raise ApiError(ErrorCode.CONFLICT, KEY_REUSED_MESSAGE, details={"idempotency_key": key})
        return note

    found = existing()
    if found is not None:
        return replay(found), False
    note = IncidentNote(id=f"inn-{uuid4().hex}", incident_id=incident.id, author_type=actor.actor_type.value,
                        author_id=actor.actor_id, body=body, idempotency_key=key,
                        request_fingerprint=request_fingerprint, created_at=now)
    try:
        with db.begin_nested():
            db.add(note)
            db.flush()
            _event(db, incident, IncidentEventType.NOTE_ADDED, actor, now, note_id=note.id)
            incident.updated_at = now
            db.flush()
    except IntegrityError:
        winner = existing()
        if winner is None:
            raise
        return replay(winner), False
    return note, True


def notes_for(db: Session, incident_id: str, *, author_type: IncidentActorType | None = None) -> list[IncidentNote]:
    """Oldest first. Phase 2.9A: notes written at the same instant keep the
    order they were written in — the autoincrement id of their `note_added`
    event — rather than the order of their random ids."""
    added = (select(IncidentEvent.note_id, IncidentEvent.id.label("event_id"))
             .where(IncidentEvent.incident_id == incident_id,
                    IncidentEvent.event_type == IncidentEventType.NOTE_ADDED.value)
             .subquery())
    query = (select(IncidentNote).outerjoin(added, added.c.note_id == IncidentNote.id)
             .where(IncidentNote.incident_id == incident_id))
    if author_type is not None:
        query = query.where(IncidentNote.author_type == author_type.value)
    return list(db.scalars(query.order_by(IncidentNote.created_at, added.c.event_id, IncidentNote.id)))


def events_for(db: Session, incident_id: str) -> list[IncidentEvent]:
    return list(db.scalars(select(IncidentEvent).where(IncidentEvent.incident_id == incident_id)
                           .order_by(IncidentEvent.id)))


# --- Operations ----------------------------------------------------------------------------------------------


def load_incident(db: Session, incident_id: str) -> Incident:
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Incident not found.")
    return incident


def incident_queue(db: Session, *, status: IncidentStatus | None, severity: IncidentSeverity | None,
                   job_id: str | None, limit: int, offset: int) -> tuple[list[Incident], int]:
    """Newest first; filters only narrow the list (no ranking is invented)."""
    query = select(Incident)
    if status is not None:
        query = query.where(Incident.status == status.value)
    if severity is not None:
        query = query.where(Incident.severity == severity.value)
    if job_id is not None:
        query = query.where(Incident.job_id == job_id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(Incident.created_at.desc(), Incident.id.desc()).limit(limit).offset(offset))
    return list(rows), total


def change_status(db: Session, incident: Incident, to_status: IncidentStatus, actor: Actor, now: datetime,
                  reason: str | None) -> Incident:
    """Only an `ALLOWED_TRANSITIONS` move (409 `invalid_transition`
    otherwise); compare-and-set on the current status (409 `stale_status`
    when another change won: nothing written)."""
    current = IncidentStatus(incident.status)
    if to_status not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ApiError(ErrorCode.CONFLICT, f"An incident cannot move from {current.value} to {to_status.value}.",
                       details={"reason": "invalid_transition", "from_status": current.value,
                                "to_status": to_status.value})
    values: dict[str, Any] = {"status": to_status.value, "updated_at": now}
    if to_status is IncidentStatus.ACKNOWLEDGED:
        values["acknowledged_at"] = now
    moved = db.execute(update(Incident).where(Incident.id == incident.id, Incident.status == current.value)
                       .values(**values).execution_options(synchronize_session=False)).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        raise ApiError(ErrorCode.CONFLICT, "The incident changed meanwhile; reload it.",
                       details={"reason": "stale_status"})
    db.refresh(incident)
    _event(db, incident, IncidentEventType.STATUS_CHANGED, actor, now, from_status=current.value,
           to_status=to_status.value, details={"reason": reason} if reason else None)
    db.flush()
    return incident
