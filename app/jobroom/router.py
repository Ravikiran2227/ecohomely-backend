"""Job room (INSTANT_JOB_ROOM_ENABLED; every route is absent - 404 - while off).
Customer: GET /customer/jobs/{id}/progress · GET/POST /customer/jobs/{id}/messages · POST /customer/jobs/{id}/reschedule
Worker:   GET/POST /worker/jobs/{id}/messages · GET /worker/performance
Messages are open only while a partner is on the job; long digit runs (phone numbers) are removed, so chat never
becomes a contact reveal. A booking can be moved only before any partner was offered it."""

import re
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, field_serializer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth.dependencies import CurrentWorker
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.identity import CurrentCustomer
from app.evidence import service as evidence_service
from app.evidence.dependencies import AppEvidenceLimits, AppEvidenceStorage
from app.evidence.models import AuditActorType
from app.jobroom.models import JobMessage
from app.jobs import completion
from app.jobs.checklist_catalog import template_for_job
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.jobs.transitions import load_owned_job
from app.ratings.models import JobRating
from app.staff.models import StaffRole as R
from app.workers.dependencies import CurrentWorkerRecord, DbSession

customer_router = APIRouter(prefix="/customer", tags=["job room"])
worker_router = APIRouter(prefix="/worker", tags=["job room"])
staff_router = APIRouter(prefix="/operations/job-messages", tags=["job room"])

CHAT_OPEN = frozenset({JobStatus.ASSIGNED, JobStatus.ACCEPTED, JobStatus.EN_ROUTE, JobStatus.ARRIVED,
                       JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED,
                       JobStatus.EVIDENCE_SUBMITTED, JobStatus.CUSTOMER_CONFIRMATION})
MOVABLE = frozenset({JobStatus.PAYMENT_PENDING, JobStatus.REQUESTED, JobStatus.VALIDATED,
                     JobStatus.READY_FOR_DISPATCH})
MESSAGE_LIMIT = 200
PHOTOS_VISIBLE = frozenset({JobStatus.EVIDENCE_SUBMITTED, JobStatus.CUSTOMER_CONFIRMATION, JobStatus.QUALITY_REVIEW,
                            JobStatus.RE_CLEAN_REQUIRED, JobStatus.QUALITY_PASSED, JobStatus.COMPLETED})
_NUMBER = re.compile(r"\+?\d(?:[\s().-]*\d){7,}")


def _iso(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class MessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Message(BaseModel):
    id: str
    sender: str
    body: str
    created_at: datetime

    @field_serializer("created_at")
    def _utc(self, value: datetime) -> str:
        return _iso(value)


class Messages(BaseModel):
    open: bool
    items: list[Message]


class ProgressItem(BaseModel):
    title: str
    required: bool
    done: bool


class Progress(BaseModel):
    job_id: str
    status: str
    checklist_submitted: bool
    items: list[ProgressItem]
    photos: dict[str, int]


class Reschedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scheduled_at: AwareDatetime


class Rescheduled(BaseModel):
    job_id: str
    status: str
    scheduled_at: str


class Performance(BaseModel):
    completed_jobs: int
    cancelled_jobs: int
    no_show_jobs: int
    ratings_count: int
    average_stars: float | None


def _messages(db: Session, job: Job, worker_id: str | None = None) -> Messages:
    query = select(JobMessage).where(JobMessage.job_id == job.id)
    if worker_id is not None:
        query = query.where(JobMessage.worker_id == worker_id)
    newest = db.scalars(query.order_by(JobMessage.created_at.desc(), JobMessage.id.desc()).limit(MESSAGE_LIMIT))
    rows = list(newest)[::-1]
    return Messages(open=job.assigned_worker_id is not None and job.status in CHAT_OPEN,
                    items=[Message(id=r.id, sender=r.sender, body=r.body, created_at=r.created_at) for r in rows])


def _send(db: Session, job: Job, sender: str, body: str, now: datetime) -> None:
    if job.assigned_worker_id is None or job.status not in CHAT_OPEN:
        raise ApiError(ErrorCode.CONFLICT, "Messages are closed for this booking.", details={"reason": "chat_closed"})
    db.add(JobMessage(id=f"msg-{uuid4().hex}", job_id=job.id, worker_id=job.assigned_worker_id, sender=sender,
                      body=_NUMBER.sub("[number removed]", body), created_at=now))
    db.commit()


@customer_router.get("/jobs/{job_id}/messages", response_model=Messages)
def customer_messages(job_id: str, customer: CurrentCustomer, db: DbSession) -> Messages:
    return _messages(db, customers.owned_job(db, customer.id, job_id))


@customer_router.post("/jobs/{job_id}/messages", response_model=Messages)
def customer_send(job_id: str, body: MessageBody, customer: CurrentCustomer, db: DbSession, now: Now) -> Messages:
    job = customers.owned_job(db, customer.id, job_id)
    _send(db, job, "customer", body.body, now)
    return _messages(db, job)


@worker_router.get("/jobs/{job_id}/messages", response_model=Messages)
def worker_messages(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession) -> Messages:
    job = load_owned_job(db, job_id, identity)
    return _messages(db, job, identity.worker_id)


@worker_router.post("/jobs/{job_id}/messages", response_model=Messages)
def worker_send(job_id: str, body: MessageBody, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                now: Now) -> Messages:
    job = load_owned_job(db, job_id, identity)
    _send(db, job, "partner", body.body, now)
    return _messages(db, job, identity.worker_id)


@customer_router.get("/jobs/{job_id}/progress", response_model=Progress)
def progress(job_id: str, customer: CurrentCustomer, db: DbSession) -> Progress:
    """What the customer may see of the work: step names and whether each is done, and photo counts only."""
    job = customers.owned_job(db, customer.id, job_id)
    rows = completion.checklist_rows(db, job.id)
    items = ([ProgressItem(title=r.title, required=r.is_required, done=r.is_completed) for r in rows] if rows
             else [ProgressItem(title=t.title, required=t.is_required, done=False) for t in template_for_job(job)])
    photos: dict[str, int] = {}
    for row in completion.evidence_rows(db, job.id):
        photos[str(row.evidence_type)] = photos.get(str(row.evidence_type), 0) + 1
    return Progress(job_id=job.id, status=job.status, checklist_submitted=bool(rows), items=items, photos=photos)


@customer_router.get("/jobs/{job_id}/photos")
def photos(job_id: str, customer: CurrentCustomer, db: DbSession, now: Now, storage: AppEvidenceStorage,
           limits: AppEvidenceLimits) -> dict[str, list[dict[str, str]]]:
    """Short-lived signed links to the verified before/after photos of the customer's own job. Each link is audited."""
    job = customers.owned_job(db, customer.id, job_id)
    items: list[dict[str, str]] = []
    if job.status in PHOTOS_VISIBLE:
        for row in completion.evidence_rows(db, job.id):
            if str(row.evidence_type) not in ("before", "after") or row.evidence_upload_id is None:
                continue
            try:
                read = evidence_service.issue_signed_read(db, storage, limits, job, row.id,
                                                          actor_type=AuditActorType.CUSTOMER, actor_id=customer.id,
                                                          now=now)
            except ApiError as refused:
                if refused.code != ErrorCode.CONFLICT:
                    raise
                continue
            items.append({"id": row.id, "type": str(row.evidence_type), "url": read.url})
        db.commit()
    return {"items": items}


@customer_router.post("/jobs/{job_id}/reschedule", response_model=Rescheduled)
def reschedule(job_id: str, body: Reschedule, customer: CurrentCustomer, db: DbSession, now: Now) -> Rescheduled:
    job = customers.owned_job(db, customer.id, job_id)
    job = db.scalar(select(Job).where(Job.id == job.id).with_for_update().execution_options(populate_existing=True))
    if job.status not in MOVABLE or job.assigned_worker_id is not None:
        raise ApiError(ErrorCode.CONFLICT, "A partner already has this booking. Cancel it or contact support.",
                       details={"reason": "too_late_to_reschedule"})
    customers._check_schedule(body.scheduled_at, job.estimated_duration_minutes, now)
    job.scheduled_at = body.scheduled_at.astimezone(UTC)
    job.booking_timing = "scheduled"
    db.commit()
    return Rescheduled(job_id=job.id, status=job.status, scheduled_at=_iso(job.scheduled_at))


@worker_router.get("/performance", response_model=Performance)
def performance(identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession) -> Performance:
    counts = dict(db.execute(select(Job.status, func.count()).where(Job.assigned_worker_id == identity.worker_id)
                             .group_by(Job.status)).all())
    total, average = db.execute(select(func.count(), func.avg(JobRating.stars)).where(
        JobRating.party == "customer", JobRating.ratee_id == identity.worker_id)).one()
    return Performance(completed_jobs=counts.get(JobStatus.COMPLETED, 0),
                       cancelled_jobs=counts.get(JobStatus.CANCELLED, 0), no_show_jobs=counts.get(JobStatus.NO_SHOW, 0),
                       ratings_count=total, average_stars=None if average is None else round(float(average), 2))


SupportStaff = Annotated[StaffActor, Depends(require_staff_role(R.CS, R.SA))]


class ViewReason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


@staff_router.post("/{job_id}", response_model=Messages)
def staff_messages(job_id: str, body: ViewReason, actor: SupportStaff, db: DbSession, now: Now) -> Messages:
    """One job's chat, for a complaint or a safety case. Every view is logged with its reason."""
    job = db.get(Job, job_id)
    if job is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No booking with that id.")
    record(db, kind="job_chat_viewed", actor=actor.subject, roles=actor.roles, subject=job.id, now=now,
           after={"reason": body.reason})
    db.commit()
    return _messages(db, job)
