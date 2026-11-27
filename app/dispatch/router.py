"""DEVELOPMENT/OPERATIONS ONLY dispatch endpoints (Module 25). Mounted only
when dev auth is active, and only an operations principal
(`dev-operations:<id>`) may call them; workers get 403. All logic lives in
`DispatchService`."""

from datetime import timedelta

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.core.clock import Now
from app.dispatch.service import Candidate, DispatchService
from app.jobs.schemas import JobResponse
from app.offers.schemas import OfferResponse
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev/dispatch", tags=["dev dispatch"])


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Optional operator filter; no workforce rule is applied otherwise.
    workforce_type: WorkforceType | None = None


class OfferRequest(PreviewRequest):
    # Omitted: the top-ranked dispatchable candidate.
    worker_id: str | None = Field(default=None, min_length=1, max_length=64)
    valid_for_minutes: int = Field(ge=1, le=24 * 60)


class CandidateResponse(BaseModel):
    rank: int
    worker_id: str
    workforce_type: WorkforceType
    worker_active: bool
    eligibility_status: str
    eligibility_reason: str
    training_status: str | None
    availability_status: str | None  # null: never set
    is_available: bool
    max_capacity: int | None  # null: no capacity record
    current_workload: int
    has_capacity: bool
    # null: the job has no territory, so none is required (Module 30).
    territory_covered: bool | None
    # Empty means the worker can receive the job.
    exclusion_reasons: list[str]

    @classmethod
    def of(cls, c: Candidate) -> "CandidateResponse":
        return cls(
            rank=c.rank, worker_id=c.worker_id, workforce_type=c.workforce_type, worker_active=c.worker_active,
            eligibility_status=c.eligibility.status.value, eligibility_reason=c.eligibility.reason,
            training_status=c.eligibility.training_status.value if c.eligibility.training_status else None,
            availability_status=c.availability.status.value if c.availability.status else None,
            is_available=c.availability.is_available,
            max_capacity=c.capacity.max_capacity, current_workload=c.capacity.current_workload,
            has_capacity=c.capacity.has_capacity, territory_covered=c.territory_covered,
            exclusion_reasons=[r.value for r in c.exclusion_reasons],
        )


class PreviewResponse(BaseModel):
    job: JobResponse
    # The job's dispatch territory; null: no territory filter (Module 30).
    territory_id: str | None
    candidates: list[CandidateResponse]


class OfferResultResponse(BaseModel):
    job: JobResponse
    offer: OfferResponse
    candidate: CandidateResponse


@router.post("/jobs/{job_id}/preview", response_model=PreviewResponse)
def preview(job_id: str, request: Request, actor: OperationsActor, db: DbSession, now: Now,
            body: PreviewRequest | None = None) -> PreviewResponse:
    """Ranked candidates with exclusion reasons. Changes nothing."""
    job, ranked = DispatchService.from_settings(db, now, request.app.state.settings).preview(job_id, (body or PreviewRequest()).workforce_type)
    return PreviewResponse(job=JobResponse.from_job(job), territory_id=job.territory_id,
                           candidates=[CandidateResponse.of(c) for c in ranked])


@router.post("/jobs/{job_id}/offer", response_model=OfferResultResponse)
def offer(job_id: str, body: OfferRequest, request: Request, actor: OperationsActor, db: DbSession,
          now: Now) -> OfferResultResponse:
    """Creates exactly one PENDING offer (READY_FOR_DISPATCH -> OFFERED)."""
    job, created, chosen = DispatchService.from_settings(db, now, request.app.state.settings).offer_job(
        job_id, valid_for=timedelta(minutes=body.valid_for_minutes), worker_id=body.worker_id,
        workforce_type=body.workforce_type, requested_by=actor.subject,
    )
    return OfferResultResponse(job=JobResponse.from_job(job), offer=OfferResponse.from_offer(created),
                               candidate=CandidateResponse.of(chosen))
