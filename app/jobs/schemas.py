from datetime import UTC, datetime

from typing import Any

from pydantic import BaseModel, SerializerFunctionWrapHandler, field_serializer, model_serializer
from sqlalchemy import select
from sqlalchemy.orm import object_session

from app.auth.identity import WorkforceType
from app.jobs.enums import JobPriority, JobStatus
from app.jobs.events import ActorType, JobEvent, JobEventType
from app.jobs.models import Job


class JobResponse(BaseModel):
    """Maps field-for-field to the Worker App's `Job` model:

    package_name -> packageName (job title), estimated_duration_minutes ->
    estimatedDuration, assigned_worker_id -> workerId,
    assigned_workforce_type -> assignedWorkforceType (taken from the assigned
    worker, not stored twice). `history` is not served yet.
    """

    id: str
    assigned_worker_id: str | None
    assigned_workforce_type: WorkforceType | None
    customer_name: str
    service_category: str
    package_name: str
    instructions: str | None
    address: str
    area: str
    latitude: float
    longitude: float
    scheduled_at: datetime
    estimated_duration_minutes: int
    priority: JobPriority
    status: JobStatus
    created_at: datetime
    updated_at: datetime
    # Phase 2.4C (additive): the job a follow-up re-clean re-cleans; null for
    # every other job.
    re_clean_of_job_id: str | None
    # Instant Cycle 2 (additive; omitted for a job without an online payment):
    # `captured` (paid online), `partially_refunded`, `refunded`, `created`
    # (awaiting payment) or `cancelled`. Never an amount.
    payment_status: str | None = None
    # S1-T6 (E-58 EXTEND, contract v0.3 CR-A2 / CR-A10h): set ONLY by the partner's own reads (`for_partner`), omitted
    # elsewhere. `fee_minor`: the partner's fixed fee (as E-52); `payment_state`: per kind `paid`/`due`/`none`, never an
    # amount; `customer_first_name`: the first name only.
    fee_minor: int | None = None
    payment_state: dict[str, str] | None = None
    customer_first_name: str | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_payment_status(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for optional in ("payment_status", "fee_minor", "payment_state", "customer_first_name"):
            if data.get(optional, 0) is None:
                data.pop(optional)
        return data

    @classmethod
    def for_partner(cls, job: Job) -> "JobResponse":
        """E-58 (S1-T6): the assigned partner's own view. The customer appears by first name only and never with a
        phone (contact only through SOS); the street address is shown only while the job is live (from acceptance
        until it ends): an ended job (completed / cancelled / no-show) keeps the area, the address is blanked and the
        coordinates are rounded to 2 decimals (about 1 km). Adds the fee and the per-kind payment state."""
        from app.offers.schemas import partner_fee_minor  # local: offers imports the job modules

        base = cls.from_job(job)
        first = (job.customer_name or "").strip().split(" ")[0] if job.customer_name else ""
        update: dict[str, Any] = {"customer_name": first, "customer_first_name": first,
                                  "fee_minor": partner_fee_minor(job), "payment_state": _payment_state(job)}
        if job.status in PARTNER_ENDED_STATUSES:
            update.update(address="", latitude=round(job.latitude, 2), longitude=round(job.longitude, 2))
        return base.model_copy(update=update)

    @field_serializer("scheduled_at", "created_at", "updated_at")
    def _as_utc(self, value: datetime) -> str:
        # Always emit an explicit offset; naive values (SQLite) are UTC.
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()

    @classmethod
    def from_job(cls, job: Job) -> "JobResponse":
        worker = job.assigned_worker
        return cls(
            id=job.id,
            assigned_worker_id=job.assigned_worker_id,
            assigned_workforce_type=WorkforceType(worker.workforce_type) if worker else None,
            customer_name=job.customer_name,
            service_category=job.service_category,
            package_name=job.package_name,
            instructions=job.instructions,
            address=job.address,
            area=job.area,
            latitude=job.latitude,
            longitude=job.longitude,
            scheduled_at=job.scheduled_at,
            estimated_duration_minutes=job.estimated_duration_minutes,
            priority=JobPriority(job.priority),
            status=JobStatus(job.status),
            created_at=job.created_at,
            updated_at=job.updated_at,
            re_clean_of_job_id=job.re_clean_of_job_id,
            payment_status=_payment_status(job),
        )


def _payment_status(job: Job) -> str | None:
    from app.payments.models import Payment  # local: payments imports the job modules

    session = object_session(job)
    return session.scalar(select(Payment.status).where(Payment.job_id == job.id, Payment.kind == "advance")
                          .order_by(Payment.sequence).limit(1)) if session else None


PARTNER_ENDED_STATUSES = frozenset({JobStatus.COMPLETED.value, JobStatus.CANCELLED.value, JobStatus.NO_SHOW.value})
PAID_PAYMENT_STATUSES = ("captured", "partially_refunded", "refunded")


def _payment_state(job: Job) -> dict[str, str]:
    """Per kind (`advance`, `balance`, `extra`): `due` while a payment of that kind awaits the customer, `paid` when
    every live payment of that kind is captured, else `none`. Never an amount (CR-A10h)."""
    from app.payments.models import Payment  # local: payments imports the job modules

    state = {"advance": "none", "balance": "none", "extra": "none"}
    session = object_session(job)
    if session is None:
        return state
    rows = session.execute(select(Payment.kind, Payment.status).where(Payment.job_id == job.id)).all()
    for kind in state:
        statuses = [status for k, status in rows if k == kind]
        if "created" in statuses:
            state[kind] = "due"
        elif any(s in PAID_PAYMENT_STATUSES for s in statuses):
            state[kind] = "paid"
    return state


class JobListResponse(BaseModel):
    items: list[JobResponse]
    # S1-T6 (E-58): paging of the partner's list (`limit`, `offset`, `view`); omitted by older callers.
    limit: int | None = None
    offset: int | None = None
    view: str | None = None
    has_more: bool | None = None


class JobEventResponse(BaseModel):
    """One entry of a job's history. `from_status`/`to_status` are null for
    events that don't change status (an offer rejected, a customer
    declining)."""

    id: int
    job_id: str
    event_type: JobEventType
    from_status: JobStatus | None
    to_status: JobStatus | None
    actor_type: ActorType
    actor_id: str | None
    created_at: datetime
    metadata: dict[str, Any] | None

    @field_serializer("created_at")
    def _as_utc(self, value: datetime) -> str:
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()

    @classmethod
    def from_event(cls, event: JobEvent) -> "JobEventResponse":
        return cls(
            id=event.id, job_id=event.job_id, event_type=JobEventType(event.event_type),
            from_status=JobStatus(event.from_status) if event.from_status else None,
            to_status=JobStatus(event.to_status) if event.to_status else None,
            actor_type=ActorType(event.actor_type), actor_id=event.actor_id,
            created_at=event.created_at, metadata=event.details,
        )


class JobEventListResponse(BaseModel):
    items: list[JobEventResponse]
