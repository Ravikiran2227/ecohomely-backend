"""Job event history (Module 24): the append-only audit trail of a job.

Status-change events are written by `transitions.compare_and_set` — the
single guarded write every authoritative transition goes through — in the
same transaction as the status change, so there is never a status change
without its event or an event without its status change. A failed,
refused or stale operation writes neither. The few job operations that
don't change status but are part of an existing flow (an offer rejected, a
customer declining) record through `record_job_event` from the service
layer. Nothing updates or deletes events.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db.base import Base, in_values
from app.jobs.enums import JobStatus


class ActorType(StrEnum):
    WORKER = "worker"
    CUSTOMER = "customer"
    QUALITY_REVIEWER = "quality_reviewer"
    SYSTEM = "system"


class JobEventType(StrEnum):
    # Module 54 customer intake: the customer's request (null -> REQUESTED),
    # Operations validation (REQUESTED -> VALIDATED) and the release of that
    # validated job into the dispatch queue (VALIDATED -> READY_FOR_DISPATCH).
    # `dispatch_ready` is the FIRST entry into the queue; `dispatch_reopened`
    # stays reserved for a job returning to it.
    REQUESTED = "requested"
    VALIDATED = "validated"
    DISPATCH_READY = "dispatch_ready"
    OFFERED = "offered"
    ACCEPTED = "accepted"
    JOURNEY_STARTED = "journey_started"
    ARRIVED = "arrived"
    SCOPE_CONFIRMED = "scope_confirmed"
    STARTED = "started"
    CHECKLIST_COMPLETED = "checklist_completed"
    EVIDENCE_SUBMITTED = "evidence_submitted"
    CUSTOMER_CONFIRMED = "customer_confirmed"
    QUALITY_REVIEW_STARTED = "quality_review_started"
    QUALITY_PASSED = "quality_passed"
    QUALITY_FAILED = "quality_failed"
    # The job is back in READY_FOR_DISPATCH: OFFERED -> after the job's offer
    # was rejected or expired (Module 29); OFFERED/ASSIGNED -> operations
    # released a pre-assigned job (Modules 42/43, `unassigned_worker_id`,
    # `requested_by`). Metadata names the offer (if any), worker and reason.
    DISPATCH_REOPENED = "dispatch_reopened"
    # No status change:
    OFFER_REJECTED = "offer_rejected"
    CUSTOMER_DECLINED = "customer_declined"
    # Phase 2.4C re-clean (`app/reclean/`), no status change: on the parent,
    # Operations created its follow-up; on the chain's root, a follow-up
    # failed quality review again, or passed and resolved the chain's issues.
    RE_CLEAN_CREATED = "re_clean_created"
    RE_CLEAN_FAILED = "re_clean_failed"
    RE_CLEAN_RESOLVED = "re_clean_resolved"
    # Instant Cycle 2 (Migration Batch A). `payment_pending`: a priced booking
    # was created awaiting payment (null -> PAYMENT_PENDING, instead of
    # `requested`); `payment_captured`: its payment was confirmed
    # (PAYMENT_PENDING -> REQUESTED); `cancelled` / `no_show`: the terminal
    # moves of `app/cancellations/`.
    PAYMENT_PENDING = "payment_pending"
    PAYMENT_CAPTURED = "payment_captured"
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"
    # T-M2 (E-93 "Assign directly", migration 0033): staff assigned a job in the queue to one partner without an offer
    # (READY_FOR_DISPATCH -> ASSIGNED). The partner still has to accept (ASSIGNED -> ACCEPTED, as for a pre-assigned job).
    ASSIGNED = "assigned"


# Every status a transition can reach -> the event it records.
# READY_FOR_DISPATCH maps to `dispatch_reopened`; the Module 54 first entry
# passes `dispatch_ready` explicitly (`compare_and_set(event_type=...)`).
EVENT_TYPE_BY_TARGET: dict[JobStatus, JobEventType] = {
    JobStatus.REQUESTED: JobEventType.PAYMENT_CAPTURED,  # the only transition INTO requested
    JobStatus.CANCELLED: JobEventType.CANCELLED,
    JobStatus.NO_SHOW: JobEventType.NO_SHOW,
    JobStatus.VALIDATED: JobEventType.VALIDATED,
    JobStatus.READY_FOR_DISPATCH: JobEventType.DISPATCH_REOPENED,
    JobStatus.OFFERED: JobEventType.OFFERED,
    JobStatus.ASSIGNED: JobEventType.ASSIGNED,
    JobStatus.ACCEPTED: JobEventType.ACCEPTED,
    JobStatus.EN_ROUTE: JobEventType.JOURNEY_STARTED,
    JobStatus.ARRIVED: JobEventType.ARRIVED,
    JobStatus.SCOPE_CONFIRMED: JobEventType.SCOPE_CONFIRMED,
    JobStatus.IN_PROGRESS: JobEventType.STARTED,
    JobStatus.CHECKLIST_COMPLETED: JobEventType.CHECKLIST_COMPLETED,
    JobStatus.EVIDENCE_SUBMITTED: JobEventType.EVIDENCE_SUBMITTED,
    JobStatus.CUSTOMER_CONFIRMATION: JobEventType.CUSTOMER_CONFIRMED,
    JobStatus.QUALITY_REVIEW: JobEventType.QUALITY_REVIEW_STARTED,
    JobStatus.COMPLETED: JobEventType.QUALITY_PASSED,
    JobStatus.RE_CLEAN_REQUIRED: JobEventType.QUALITY_FAILED,
}


@dataclass(frozen=True)
class JobActor:
    """Who caused an event. `id` is the worker / reviewer id; customers have
    no identity of their own yet and the system has none."""

    type: ActorType
    id: str | None = None

    @classmethod
    def worker(cls, worker_id: str) -> "JobActor":
        return cls(ActorType.WORKER, worker_id)

    @classmethod
    def quality_reviewer(cls, reviewer_id: str) -> "JobActor":
        return cls(ActorType.QUALITY_REVIEWER, reviewer_id)


CUSTOMER = JobActor(ActorType.CUSTOMER)
SYSTEM = JobActor(ActorType.SYSTEM)

_STATUSES = [s.value for s in JobStatus]


class JobEvent(Base):
    __tablename__ = "job_events"
    __table_args__ = (
        CheckConstraint(in_values("event_type", [t.value for t in JobEventType]), name="type_valid"),
        CheckConstraint(in_values("actor_type", [a.value for a in ActorType]), name="actor_type_valid"),
        CheckConstraint(f"from_status IS NULL OR {in_values('from_status', _STATUSES)}",
                        name="from_status_valid"),
        CheckConstraint(f"to_status IS NULL OR {in_values('to_status', _STATUSES)}", name="to_status_valid"),
        # A worker / reviewer event always says which one.
        CheckConstraint("actor_type NOT IN ('worker', 'quality_reviewer') OR actor_id IS NOT NULL",
                        name="actor_identified"),
        # "A job's history, in order": job_id, then time, then insertion order.
        Index("ix_job_events_job_id_created_at", "job_id", "created_at", "id"),
    )

    # Monotonic, so it breaks ties between events with the same timestamp.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # RESTRICT: a job with history can't silently lose its audit trail.
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # Column is named `metadata` (reserved as an attribute name on models).
    details: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSON, nullable=True)


def record_job_event(
    db: Session,
    *,
    job_id: str,
    event_type: JobEventType,
    actor: JobActor,
    now: datetime,
    from_status: JobStatus | None = None,
    to_status: JobStatus | None = None,
    metadata: dict[str, Any] | None = None,
) -> JobEvent:
    """Appends one event in the caller's transaction (flushed, so a failure
    surfaces here and the whole request rolls back)."""
    event = JobEvent(
        job_id=job_id, event_type=event_type.value, actor_type=actor.type.value, actor_id=actor.id,
        from_status=from_status.value if from_status else None,
        to_status=to_status.value if to_status else None,
        created_at=now, details=metadata or None,
    )
    db.add(event)
    db.flush()
    if db.info.get("instant_notifications_enabled"):
        # Instant Cycle 3: the outbox row(s) for this event, same transaction.
        from app.notifications.service import on_job_event

        on_job_event(db, job_id=job_id, event_type=event_type.value, metadata=metadata, now=now)
    return event


def events_for(db: Session, job_id: str) -> list[JobEvent]:
    """Oldest first; ties on the timestamp keep insertion order."""
    return list(db.scalars(
        select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.created_at, JobEvent.id)
    ).all())
