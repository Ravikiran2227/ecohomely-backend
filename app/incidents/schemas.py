"""Phase 2.8C: incident API request/response contracts.

Worker responses never carry Operations notes, staff identities or status
change reasons (`WorkerIncidentResponse`); Operations responses carry the
full record and audit history (`OperationsIncidentResponse`)."""

from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, StringConstraints, field_serializer

from app.incidents.models import (
    URGENT_SEVERITIES, Incident, IncidentEvent, IncidentEventType, IncidentNote, IncidentSeverity, IncidentStatus,
    IncidentType,
)

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
JobId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite returns naive UTC
    return aware.astimezone(UTC).isoformat()


class _Times(BaseModel):
    @field_serializer("*", when_used="always", check_fields=False)
    def _times_as_utc(self, value: Any) -> Any:
        return _utc(value) if isinstance(value, datetime) else value


# --- Requests ------------------------------------------------------------------------------------------------


class IncidentReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: JobId
    incident_type: IncidentType
    severity: IncidentSeverity
    title: Title
    description: LongText


class IncidentNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: LongText


class IncidentStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_status: IncidentStatus
    reason: Reason | None = None


# --- Operations contact --------------------------------------------------------------------------------------


class OperationsContact(BaseModel):
    """The approved Operations contact. `available: false` when none is
    configured — the app must not suggest a number. No message, call or
    alert is sent by the system."""

    available: bool
    phone: str | None

    @classmethod
    def from_setting(cls, phone: str) -> "OperationsContact":
        return cls(available=bool(phone), phone=phone or None)


# --- Worker responses ----------------------------------------------------------------------------------------


class WorkerNote(_Times):
    id: str
    body: str
    created_at: datetime


class WorkerHistoryEntry(_Times):
    """A report or status change; no actor identity, no reason."""

    event_type: str
    from_status: str | None
    to_status: str | None
    created_at: datetime


class WorkerIncidentSummary(_Times):
    id: str
    job_id: str
    incident_type: IncidentType
    severity: IncidentSeverity
    status: IncidentStatus
    title: str
    description: str  # the reporter's own text
    created_at: datetime
    updated_at: datetime
    acknowledged_at: datetime | None

    @classmethod
    def of(cls, incident: Incident) -> "WorkerIncidentSummary":
        return cls(id=incident.id, job_id=incident.job_id, incident_type=IncidentType(incident.incident_type),
                   severity=IncidentSeverity(incident.severity), status=IncidentStatus(incident.status),
                   title=incident.title, description=incident.description, created_at=incident.created_at,
                   updated_at=incident.updated_at, acknowledged_at=incident.acknowledged_at)


class WorkerIncidentResponse(WorkerIncidentSummary):
    notes: list[WorkerNote]  # the worker's own notes only
    history: list[WorkerHistoryEntry]
    # High/critical only: the approved Operations contact (or `available: false`).
    urgent_contact: OperationsContact | None

    @classmethod
    def build(cls, incident: Incident, notes: list[IncidentNote], events: list[IncidentEvent],
              contact_phone: str) -> "WorkerIncidentResponse":
        summary = WorkerIncidentSummary.of(incident)
        return cls(
            **summary.model_dump(),
            notes=[WorkerNote(id=n.id, body=n.body, created_at=n.created_at) for n in notes],
            history=[WorkerHistoryEntry(event_type=e.event_type, from_status=e.from_status, to_status=e.to_status,
                                        created_at=e.created_at)
                     for e in events if e.event_type != IncidentEventType.NOTE_ADDED.value],
            urgent_contact=(OperationsContact.from_setting(contact_phone)
                            if IncidentSeverity(incident.severity) in URGENT_SEVERITIES else None),
        )


class WorkerIncidentList(BaseModel):
    items: list[WorkerIncidentSummary]
    limit: int
    offset: int
    total: int
    has_more: bool


class WorkerNoteResponse(_Times):
    id: str
    incident_id: str
    body: str
    created_at: datetime


# --- Operations responses ------------------------------------------------------------------------------------


class OperationsNote(_Times):
    id: str
    author_type: str
    author_id: str
    body: str
    created_at: datetime


class OperationsHistoryEntry(_Times):
    id: int
    event_type: str
    from_status: str | None
    to_status: str | None
    actor_type: str
    actor_id: str
    note_id: str | None
    details: dict[str, Any] | None
    created_at: datetime


class OperationsIncidentSummary(WorkerIncidentSummary):
    worker_id: str

    @classmethod
    def of(cls, incident: Incident) -> "OperationsIncidentSummary":  # type: ignore[override]
        return cls(**WorkerIncidentSummary.of(incident).model_dump(), worker_id=incident.worker_id)


class OperationsIncidentResponse(OperationsIncidentSummary):
    job_status: str
    notes: list[OperationsNote]
    history: list[OperationsHistoryEntry]
    allowed_transitions: list[IncidentStatus]

    @classmethod
    def build(cls, incident: Incident, job_status: str, notes: list[IncidentNote], events: list[IncidentEvent],
              allowed: list[IncidentStatus]) -> "OperationsIncidentResponse":
        return cls(
            **OperationsIncidentSummary.of(incident).model_dump(), job_status=job_status,
            notes=[OperationsNote(id=n.id, author_type=n.author_type, author_id=n.author_id, body=n.body,
                                  created_at=n.created_at) for n in notes],
            history=[OperationsHistoryEntry(id=e.id, event_type=e.event_type, from_status=e.from_status,
                                            to_status=e.to_status, actor_type=e.actor_type, actor_id=e.actor_id,
                                            note_id=e.note_id, details=e.details, created_at=e.created_at)
                     for e in events],
            allowed_transitions=allowed,
        )


class OperationsIncidentList(BaseModel):
    items: list[OperationsIncidentSummary]
    limit: int
    offset: int
    total: int
    has_more: bool
