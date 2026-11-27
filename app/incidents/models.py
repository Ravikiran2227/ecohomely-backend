"""Phase 2.8C: incident management MVP — schema (migration 0021).

Approved direction (Phase 2.8B decisions, owner MVP):
- the ASSIGNED worker reports an incident on their own job (I-1);
- Operations alone read the queue and change statuses (I-4);
- an incident never pauses, cancels, reassigns or re-dispatches the job and
  writes no job event (I-6: no job effect);
- notes and status history are auditable: `incident_events` is append-only.

Status values (I-5): only what EVERY candidate option shares is built —
`reported` (initial) and `reported -> acknowledged`. Resolution and
cancellation are not decided yet, so they do not exist (see
`docs/phase2_8c_incident_management_mvp.md`).

Incident types and severities are the Worker App's existing values
(`ecohomely_worker/lib/features/incidents/data/models/`).

Personal data: an incident references the worker and job by id only and
copies no customer data. Title, description and notes are the author's own
free text."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class IncidentType(StrEnum):
    SAFETY_HAZARD = "safety_hazard"
    PROPERTY_DAMAGE = "property_damage"
    CUSTOMER_DISPUTE = "customer_dispute"
    ACCESS_PROBLEM = "access_problem"
    UNSAFE_WORK_CONDITION = "unsafe_work_condition"
    CHEMICAL_ISSUE = "chemical_issue"
    EQUIPMENT_PROBLEM = "equipment_problem"
    MATERIAL_PROBLEM = "material_problem"
    SCOPE_DISPUTE = "scope_dispute"
    CUSTOMER_BEHAVIOR = "customer_behavior"
    MEDICAL_OR_EMERGENCY = "medical_or_emergency"
    OTHER = "other"


class IncidentSeverity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


# Severities for which the approved Operations contact is returned (owner MVP).
URGENT_SEVERITIES = frozenset({IncidentSeverity.HIGH, IncidentSeverity.CRITICAL})


class IncidentStatus(StrEnum):
    REPORTED = "reported"
    ACKNOWLEDGED = "acknowledged"


# The ONLY transition both I-5 candidates share. Add the rest here (and to the
# status CHECK constraint, in a migration) once I-5 is decided.
ALLOWED_TRANSITIONS: dict[IncidentStatus, frozenset[IncidentStatus]] = {
    IncidentStatus.REPORTED: frozenset({IncidentStatus.ACKNOWLEDGED}),
}


class IncidentActorType(StrEnum):
    WORKER = "worker"
    OPERATIONS = "operations"


class IncidentEventType(StrEnum):
    REPORTED = "reported"
    NOTE_ADDED = "note_added"
    STATUS_CHANGED = "status_changed"


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        CheckConstraint(in_values("incident_type", [t.value for t in IncidentType]), name="incident_type_valid"),
        CheckConstraint(in_values("severity", [s.value for s in IncidentSeverity]), name="severity_valid"),
        CheckConstraint(in_values("status", [s.value for s in IncidentStatus]), name="status_valid"),
        CheckConstraint("(status = 'reported') = (acknowledged_at IS NULL)", name="acknowledged_recorded"),
        UniqueConstraint("worker_id", "idempotency_key", name="uq_incidents_worker_id_idempotency_key"),
        Index("ix_incidents_status_created_at", "status", "created_at"),
        Index("ix_incidents_worker_id_created_at", "worker_id", "created_at"),
        Index("ix_incidents_job_id", "job_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    incident_type: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IncidentNote(Base):
    """Append-only. A worker's note is visible to that worker and to
    Operations; an Operations note is internal (never shown to workers)."""

    __tablename__ = "incident_notes"
    __table_args__ = (
        CheckConstraint(in_values("author_type", [a.value for a in IncidentActorType]), name="author_type_valid"),
        UniqueConstraint("incident_id", "author_type", "author_id", "idempotency_key",
                         name="uq_incident_notes_author_idempotency_key"),
        Index("ix_incident_notes_incident_id_created_at", "incident_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    incident_id: Mapped[str] = mapped_column(String(64), ForeignKey("incidents.id", ondelete="RESTRICT"),
                                             nullable=False)
    author_type: Mapped[str] = mapped_column(String(16), nullable=False)
    author_id: Mapped[str] = mapped_column(String(64), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IncidentEvent(Base):
    """Append-only audit history: every report, note and status change, with
    its actor. Never updated or deleted."""

    __tablename__ = "incident_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [e.value for e in IncidentEventType]), name="event_type_valid"),
        CheckConstraint(in_values("actor_type", [a.value for a in IncidentActorType]), name="actor_type_valid"),
        CheckConstraint("(event_type = 'status_changed') = (to_status IS NOT NULL)", name="status_change_recorded"),
        Index("ix_incident_events_incident_id_id", "incident_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(String(64), ForeignKey("incidents.id", ondelete="RESTRICT"),
                                             nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    note_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("incident_notes.id", ondelete="RESTRICT"),
                                                nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
