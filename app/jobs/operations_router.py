"""Operations job read API (Module 47A) — DEVELOPMENT/OPERATIONS ONLY.

Read-only visibility for the Management App: the jobs list (bounded,
paginated, optional `status` / `territory_id` filters), one job, and the
job's COMPLETE event history.

Read-only means exactly that: these routes only SELECT. They never call
dispatch `reconcile`, lazy offer expiry, transitions, assignment, schedule,
availability or capacity code, and never write an event. A due offer stays
PENDING until an existing write path expires it.

Reuses the existing representations: `JobResponse` (+ the existing
`territory_id` column, operations-only as in Module 30) and
`JobEventResponse` / `events_for`. Mounted only with dev auth, like every
other operations route; `dev-operations:<id>` tokens only."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, SerializerFunctionWrapHandler, field_serializer, model_serializer
from sqlalchemy import func, select
from sqlalchemy.orm import object_session

from app.auth.dev_actors import OperationsActor
from app.jobs.enums import JobStatus
from app.jobs.events import events_for
from app.jobs.models import Job
from app.jobs.schemas import JobEventListResponse, JobEventResponse, JobResponse
from app.jobs.transitions import load_job
from app.reclean.chain import follow_ups_by_parent
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev/operations/jobs", tags=["dev operations"])

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


class OperationsJobResponse(JobResponse):
    """The existing job representation plus the job's dispatch territory
    (null: no territory). Phase 2.4C (additive): the quality issue a
    follow-up re-clean answers, and the follow-ups created from this job."""

    territory_id: str | None
    re_clean_issue_id: str | None
    follow_up_job_ids: list[str]
    # Instant Cycle 2 (omitted when absent): the frozen price, the
    # cancellation and the no-show time. The payment itself:
    # `GET /operations/jobs/{id}/payment`.
    price: "BookingPrice | None" = None
    cancellation: "Cancellation | None" = None
    no_show_at: datetime | None = None

    @field_serializer("no_show_at")
    def _no_show_utc(self, value: datetime | None) -> str | None:
        from app.payments.views import _utc

        return _utc(value) if value is not None else None

    @model_serializer(mode="wrap")
    def _omit_absent_cycle2_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for name in ("price", "cancellation", "no_show_at", "payment_status"):
            if data.get(name, 0) is None:
                data.pop(name)
        return data

    @classmethod
    def of(cls, job: Job, follow_up_job_ids: list[str] | None = None) -> "OperationsJobResponse":
        """`follow_up_job_ids`: pre-loaded by a list (`follow_ups_by_parent`);
        read from the job's session otherwise."""
        if follow_up_job_ids is None:
            session = object_session(job)
            follow_up_job_ids = follow_ups_by_parent(session, [job.id]).get(job.id, []) if session else []
        base = JobResponse.from_job(job)
        return cls(**{name: getattr(base, name) for name in JobResponse.model_fields}, territory_id=job.territory_id,
                   re_clean_issue_id=job.re_clean_issue_id, follow_up_job_ids=follow_up_job_ids,
                   price=booking_price(job), cancellation=cancellation(job), no_show_at=job.no_show_at)



class OperationsJobPage(BaseModel):
    items: list[OperationsJobResponse]
    limit: int
    offset: int
    # Jobs matching the filters, across all pages.
    total: int
    has_more: bool


Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Offset = Annotated[int, Query(ge=0)]
StatusFilter = Annotated[JobStatus | None, Query()]
TerritoryFilter = Annotated[str | None, Query(min_length=1, max_length=64)]


@router.get("", response_model=OperationsJobPage)
def list_jobs(_: OperationsActor, db: DbSession, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0,
              status: StatusFilter = None, territory_id: TerritoryFilter = None) -> OperationsJobPage:
    """Jobs, newest first (`created_at` DESC, then `id` DESC), filtered and
    paginated in the database. An unknown territory simply matches nothing."""
    conditions = []
    if status is not None:
        conditions.append(Job.status == status.value)
    if territory_id is not None:
        conditions.append(Job.territory_id == territory_id)

    total = db.scalar(select(func.count()).select_from(Job).where(*conditions)) or 0
    jobs = db.scalars(select(Job).where(*conditions).order_by(Job.created_at.desc(), Job.id.desc())
                      .limit(limit).offset(offset)).unique().all()
    follow_ups = follow_ups_by_parent(db, [j.id for j in jobs])
    return OperationsJobPage(items=[OperationsJobResponse.of(j, follow_ups.get(j.id, [])) for j in jobs],
                             limit=limit, offset=offset,
                             total=total, has_more=offset + len(jobs) < total)


@router.get("/{job_id}", response_model=OperationsJobResponse)
def get_job(job_id: str, _: OperationsActor, db: DbSession) -> OperationsJobResponse:
    """One job; 404 `not_found` ("Job not found.") if unknown."""
    return OperationsJobResponse.of(load_job(db, job_id))


@router.get("/{job_id}/events", response_model=JobEventListResponse)
def list_job_events(job_id: str, _: OperationsActor, db: DbSession) -> JobEventListResponse:
    """The job's complete history, oldest first (ties keep insertion order).
    Unlike the worker route, nothing is hidden: events of every worker's
    offers, rejections, reopenings and releases are included."""
    job = load_job(db, job_id)
    return JobEventListResponse(items=[JobEventResponse.from_event(e) for e in events_for(db, job.id)])


from app.payments.views import BookingPrice, Cancellation, booking_price, cancellation  # noqa: E402

OperationsJobResponse.model_rebuild()
