"""Phase 2.8D: scope-change MVP — schema (migration 0022).

Approved rules (owner MVP direction, Phase 2.8D, and the answers to S-1 / reasons):
- the job's ASSIGNED worker requests a change on their own job, only while
  the job is ARRIVED, SCOPE_CONFIRMED, IN_PROGRESS or CHECKLIST_COMPLETED
  (on site, before evidence — S-1 option (a));
- Operations ALONE decide, and ONE decision is final: `pending` ->
  `approved` | `rejected`. A rejection needs a reason (shown to the worker);
  an approval's reason is optional;
- a request — pending, approved or rejected — never changes the job: no
  price, schedule, assignment, status, dispatch or job event. A pending
  request does not pause the job;
- the request and its decision are auditable: `scope_change_events` is
  append-only.

No price, discount, tax, payout or any other financial field exists here.
Change types and priorities are the Worker App's existing values; the
priority is an operational signal only."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values
from app.jobs.enums import JobStatus


class ScopeChangeType(StrEnum):
    ADDITIONAL_SERVICE = "additional_service"
    SERVICE_UPGRADE = "service_upgrade"
    QUANTITY_CHANGE = "quantity_change"
    SCOPE_EXPANSION = "scope_expansion"
    SCOPE_REDUCTION = "scope_reduction"
    OUT_OF_SCOPE_REQUEST = "out_of_scope_request"
    MATERIAL_REQUIREMENT = "material_requirement"
    CUSTOMER_REQUEST = "customer_request"
    WORK_CONDITION_CHANGE = "work_condition_change"
    OTHER = "other"


class ScopeChangePriority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ScopeChangeStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


# The only moves: one Operations decision, final.
DECISIONS = frozenset({ScopeChangeStatus.APPROVED, ScopeChangeStatus.REJECTED})

# Owner answer to S-1: on site, before evidence.
REQUEST_WINDOW = frozenset({JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS,
                            JobStatus.CHECKLIST_COMPLETED})


class ScopeChangeActorType(StrEnum):
    WORKER = "worker"
    OPERATIONS = "operations"


class ScopeChangeEventType(StrEnum):
    REQUESTED = "requested"
    DECIDED = "decided"


class ScopeChange(Base):
    __tablename__ = "scope_changes"
    __table_args__ = (
        CheckConstraint(in_values("change_type", [t.value for t in ScopeChangeType]), name="change_type_valid"),
        CheckConstraint(in_values("priority", [p.value for p in ScopeChangePriority]), name="priority_valid"),
        CheckConstraint(in_values("status", [s.value for s in ScopeChangeStatus]), name="status_valid"),
        CheckConstraint("(status = 'pending') = (decided_at IS NULL)", name="decision_recorded"),
        CheckConstraint("status != 'rejected' OR decision_reason IS NOT NULL", name="rejection_has_reason"),
        CheckConstraint("requested_quantity IS NULL OR requested_quantity > 0", name="requested_quantity_positive"),
        UniqueConstraint("worker_id", "idempotency_key", name="uq_scope_changes_worker_id_idempotency_key"),
        Index("ix_scope_changes_status_created_at", "status", "created_at"),
        Index("ix_scope_changes_worker_id_created_at", "worker_id", "created_at"),
        Index("ix_scope_changes_job_id", "job_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    worker_id: Mapped[str] = mapped_column(String(64), ForeignKey("workers.id", ondelete="RESTRICT"), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    priority: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    # The job's booked package label when requested (display only; never edited).
    original_scope: Mapped[str] = mapped_column(String(200), nullable=False)
    requested_scope: Mapped[str] = mapped_column(Text, nullable=False)
    requested_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class ScopeChangeEvent(Base):
    """Append-only audit history: the request and the decision, with the
    actor. Never updated or deleted."""

    __tablename__ = "scope_change_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [e.value for e in ScopeChangeEventType]), name="event_type_valid"),
        CheckConstraint(in_values("actor_type", [a.value for a in ScopeChangeActorType]), name="actor_type_valid"),
        CheckConstraint("(event_type = 'decided') = (to_status IS NOT NULL)", name="decision_recorded"),
        Index("ix_scope_change_events_scope_change_id_id", "scope_change_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_change_id: Mapped[str] = mapped_column(String(64), ForeignKey("scope_changes.id", ondelete="RESTRICT"),
                                                 nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
