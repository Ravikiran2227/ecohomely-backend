"""Job endpoints for the authenticated worker: reads, plus the worker's own
lifecycle actions ACCEPTED -> EN_ROUTE -> ARRIVED -> SCOPE_CONFIRMED ->
IN_PROGRESS -> CHECKLIST_COMPLETED -> EVIDENCE_SUBMITTED. The worker is
always taken from the session, never the body. Customer confirmation and
quality outcomes are read-only here; workers cannot decide them."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.auth.dependencies import CurrentWorker
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.jobs import completion
from app.jobs.arrival import ArrivalRequest, validate_arrival
from app.jobs.checklist_catalog import template_for_job
from app.jobs.completion_schemas import (
    ChecklistItemResponse, ChecklistResponse, ChecklistSubmission, ChecklistSubmitResponse,
    ConfirmationEnvelope, ConfirmationResponse, EvidenceListResponse, EvidenceResponse,
    EvidenceSubmission, EvidenceSubmitResponse, QualityEnvelope, QualityIssueResponse,
    QualityReviewResponse,
)
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.jobs.completion_models import JobChecklistItem
from app.jobs.events import events_for
from app.jobs.schemas import (PARTNER_ENDED_STATUSES, JobEventListResponse, JobEventResponse, JobListResponse,
                              JobResponse)
from app.jobs.transitions import load_owned_job, transition_job
from app.offers.models import JobOffer
from app.offers.service import conflict_buffer, require_schedule_covers
from app.otp import service as otp
from app.otp.models import OtpPurpose
from app.reclean.dependencies import EvidenceRequiredForAllJobs
from app.workers.dependencies import CurrentWorkerRecord, DbSession

router = APIRouter(prefix="/worker/jobs", tags=["jobs"])


@router.get("", response_model=JobListResponse)
def list_my_jobs(worker: CurrentWorkerRecord, db: DbSession,
                 limit: Annotated[int, Query(ge=1, le=100)] = 100, offset: Annotated[int, Query(ge=0)] = 0,
                 view: Literal["active", "history"] | None = None) -> JobListResponse:
    """The jobs assigned to the current worker, earliest first (S1-T6, E-58: `view=active` = live jobs,
    `view=history` = ended jobs, latest first; `limit` (max 100) / `offset`). The partner view (`for_partner`):
    first name only, no address once the job ended, the fee and the per-kind payment state."""
    query = select(Job).where(Job.assigned_worker_id == worker.id)
    if view == "active":
        query = query.where(Job.status.not_in(PARTNER_ENDED_STATUSES)).order_by(Job.scheduled_at, Job.id)
    elif view == "history":
        query = query.where(Job.status.in_(PARTNER_ENDED_STATUSES)).order_by(Job.scheduled_at.desc(), Job.id.desc())
    else:
        query = query.order_by(Job.scheduled_at, Job.id)
    jobs = db.scalars(query.offset(offset).limit(limit + 1)).all()
    return JobListResponse(items=[JobResponse.for_partner(job) for job in jobs[:limit]], limit=limit, offset=offset,
                           view=view, has_more=len(jobs) > limit)


@router.get("/{job_id}", response_model=JobResponse)
def get_my_job(
    job_id: str,
    identity: CurrentWorker,
    _: CurrentWorkerRecord,  # rejects unknown/inactive workers first
    db: DbSession,
) -> JobResponse:
    """404 if the job doesn't exist; 403 `forbidden` if it isn't assigned to
    the current worker — no data from another worker's job is returned."""
    return JobResponse.for_partner(load_owned_job(db, job_id, identity))


@router.get("/{job_id}/events", response_model=JobEventListResponse)
def list_job_events(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                    db: DbSession) -> JobEventListResponse:
    """The job's history, oldest first (ties keep insertion order). Read
    only: events are written by the transitions themselves.

    Events of another worker's offer (a re-dispatched job's earlier attempt:
    offered -> rejected/expired -> reopened) are left out — a worker never
    sees someone else's offer. They are a closed OFFERED -> READY_FOR_DISPATCH
    loop, so the remaining status chain stays continuous. Likewise the
    release of another worker's pre-assignment (Module 43): the chain then
    starts at READY_FOR_DISPATCH, as for any dispatched job."""
    job = load_owned_job(db, job_id, identity)
    others = set(db.scalars(select(JobOffer.id).where(JobOffer.job_id == job.id,
                                                      JobOffer.worker_id != identity.worker_id)))

    def someone_elses(details: dict[str, Any] | None) -> bool:
        if not details:
            return False
        released = details.get("unassigned_worker_id")
        return details.get("offer_id") in others or (released is not None and released != identity.worker_id)

    return JobEventListResponse(items=[
        JobEventResponse.from_event(e) for e in events_for(db, job.id) if not someone_elses(e.details)
    ])


def _move(db: DbSession, job_id: str, identity: CurrentWorker, target: JobStatus, now: Now,
          validate: Any = None, metadata: dict[str, Any] | None = None) -> JobResponse:
    job = transition_job(db, job_id=job_id, worker=identity, target=target, now=now, validate=validate,
                         metadata=metadata)
    return JobResponse.from_job(job)


@router.post("/{job_id}/accept", response_model=JobResponse)
def accept_job(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
               now: Now, request: Request) -> JobResponse:
    """OFFERED/ASSIGNED -> ACCEPTED. The job is the worker's (pre-assigned);
    after the ownership and status checks, the worker's current schedule
    must cover the job's expected window (Module 39) — 409 with
    `scheduled_off` / `schedule_insufficient` otherwise, nothing written."""

    buffer = conflict_buffer(getattr(request.app.state, "settings", None))  # S1-T2 follow-up

    def check(job: Job) -> dict[str, Any]:
        require_schedule_covers(db, job, identity.worker_id, buffer)
        return {}

    return _move(db, job_id, identity, JobStatus.ACCEPTED, now, validate=check)


@router.post("/{job_id}/start-journey", response_model=JobResponse)
def start_journey(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                  now: Now) -> JobResponse:
    """ACCEPTED -> EN_ROUTE."""
    return _move(db, job_id, identity, JobStatus.EN_ROUTE, now)


@router.post("/{job_id}/arrive", response_model=JobResponse)
def mark_arrived(job_id: str, arrival: ArrivalRequest, request: Request, identity: CurrentWorker,
                 _: CurrentWorkerRecord, db: DbSession, now: Now) -> JobResponse:
    """EN_ROUTE -> ARRIVED, only within the arrival radius (INSTANT_ARRIVAL_RADIUS_M, 150 m; 422 otherwise). The
    arrival location and the distance to the booking are recorded; tracking stops here."""
    radius = float(request.app.state.settings.instant_arrival_radius_m)
    metadata = arrival.model_dump(exclude_none=True)

    def check(job: Job) -> dict[str, Any]:
        distance = validate_arrival(arrival, job.latitude, job.longitude, radius)
        metadata["distance_m"] = round(distance, 1)  # recorded in the job event (it is written after this check)
        return {
            "arrived_at": now,
            "arrival_latitude": arrival.latitude,
            "arrival_longitude": arrival.longitude,
            "arrival_accuracy_meters": arrival.accuracy_meters,
        }

    return _move(db, job_id, identity, JobStatus.ARRIVED, now, validate=check, metadata=metadata)


def _otp_enabled(request: Request) -> bool:
    return bool(getattr(request.app.state.settings, "instant_otp_enabled", False))


class ConfirmScopeBody(BaseModel):
    """T-M3 (contract E-72): the partner states that the booked scope matches what is on site. A scope that does not
    match goes through a scope change (E-73), never through this route."""

    model_config = ConfigDict(extra="forbid")

    scope_matches: bool = True


def _balance_applies(request: Request, job: Job) -> bool:
    """Payments are on and the job was priced with the 50/50 split (a job priced before it has no balance)."""
    return bool(request.app.state.settings.instant_payments_enabled and job.advance_minor is not None
                and job.balance_minor)


@router.post("/{job_id}/confirm-scope", response_model=JobResponse)
def confirm_scope(job_id: str, request: Request, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                  now: Now, body: ConfirmScopeBody | None = None) -> JobResponse:
    """ARRIVED -> SCOPE_CONFIRMED. Instant Cycle 3 (INSTANT_OTP_ENABLED): 409
    `otp_required` until the customer's start code was verified. T-M3 (E-72): the SERVER then creates the balance order
    (`kind=balance`, the frozen 50% balance, 15 minutes); 422 `scope_change_required` when the scope does not match."""
    gated = _otp_enabled(request)
    if body is not None and not body.scope_matches:
        raise ApiError(ErrorCode.VALIDATION, "A scope that does not match needs a scope change.",
                       details={"reason": "scope_change_required"})

    def check(job: Job) -> dict[str, Any]:
        if gated:
            otp.require_verified(db, job.id, OtpPurpose.START)
        return {"scope_confirmed_at": now}

    moved = _move(db, job_id, identity, JobStatus.SCOPE_CONFIRMED, now, validate=check)
    job = db.get(Job, job_id)
    if job is not None and _balance_applies(request, job):
        provider = getattr(request.app.state, "payment_provider", None)
        if provider is None:
            raise ApiError(ErrorCode.UNAVAILABLE, "The payment provider is unavailable. Please try again.")
        from app.payments import service as payments

        # A provider failure is a 503 and the request is rolled back, scope confirmation included: the partner retries.
        payments.open_balance_payment(db, job, provider, now,
                                      request.app.state.settings.instant_balance_order_expiry_minutes)
    return moved


@router.post("/{job_id}/start", response_model=JobResponse)
def start_job(job_id: str, request: Request, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
              now: Now) -> JobResponse:
    """SCOPE_CONFIRMED -> IN_PROGRESS. T-M3 (E-75, FIN-PAY-005): 409 `balance_not_paid` until the job's balance is
    captured; the app cannot skip it."""

    def check(job: Job) -> dict[str, Any]:
        if _balance_applies(request, job):
            from app.payments import service as payments

            if not payments.balance_captured(db, job.id):
                raise ApiError(ErrorCode.CONFLICT, "The balance has not been paid yet.",
                               details={"reason": "balance_not_paid"})
        return {}

    return _move(db, job_id, identity, JobStatus.IN_PROGRESS, now, validate=check)


# --- Completion flow (Module 23) ------------------------------------------


def _checklist(job: Job, rows: list[JobChecklistItem]) -> ChecklistResponse:
    """The stored checklist once submitted; before that, the server catalog
    for the job's service with nothing completed."""
    if rows:
        return ChecklistResponse(job_id=job.id, submitted=True,
                                 items=[ChecklistItemResponse.from_row(r) for r in rows])
    return ChecklistResponse(job_id=job.id, submitted=False,
                             items=[ChecklistItemResponse.from_template(t)
                                    for t in template_for_job(job)])


@router.get("/{job_id}/checklist", response_model=ChecklistResponse)
def get_checklist(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                  db: DbSession) -> ChecklistResponse:
    job = load_owned_job(db, job_id, identity)
    return _checklist(job, completion.checklist_rows(db, job.id))


@router.post("/{job_id}/checklist", response_model=ChecklistSubmitResponse)
def submit_checklist(job_id: str, body: ChecklistSubmission, identity: CurrentWorker,
                     _: CurrentWorkerRecord, db: DbSession, now: Now) -> ChecklistSubmitResponse:
    """IN_PROGRESS -> CHECKLIST_COMPLETED. 422 if a required item (per the
    server catalog) is missing/incomplete, or an item is unknown/duplicated."""
    job, rows = completion.submit_checklist(db, job_id, identity, body, now)
    return ChecklistSubmitResponse(job=JobResponse.from_job(job), checklist=_checklist(job, rows))


@router.get("/{job_id}/evidence", response_model=EvidenceListResponse)
def list_evidence(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                  db: DbSession) -> EvidenceListResponse:
    job = load_owned_job(db, job_id, identity)
    return EvidenceListResponse(items=[EvidenceResponse.from_row(r) for r in completion.evidence_rows(db, job.id)])


@router.post("/{job_id}/evidence", response_model=EvidenceSubmitResponse)
def submit_evidence(job_id: str, body: EvidenceSubmission, request: Request, identity: CurrentWorker,
                    _: CurrentWorkerRecord, db: DbSession, now: Now,
                    evidence_required: EvidenceRequiredForAllJobs) -> EvidenceSubmitResponse:
    """CHECKLIST_COMPLETED -> EVIDENCE_SUBMITTED. 422 without both a `before`
    and an `after` reference. Opens the PENDING customer confirmation.
    With EVIDENCE_STORAGE_REQUIRED every item must be a verified upload.
    Instant Cycle 3 (INSTANT_OTP_ENABLED): a CHECKLIST_COMPLETED job needs the
    customer's completion code verified first (409 `otp_required`)."""
    if _otp_enabled(request):
        owned = load_owned_job(db, job_id, identity)  # 404 / 403 exactly as before
        if owned.status == JobStatus.CHECKLIST_COMPLETED.value:
            otp.require_verified(db, owned.id, OtpPurpose.COMPLETION)
    job, rows = completion.submit_evidence(db, job_id, identity, body, now,
                                           require_stored_evidence=evidence_required)
    return EvidenceSubmitResponse(job=JobResponse.from_job(job),
                                  evidence=[EvidenceResponse.from_row(r) for r in rows])


@router.get("/{job_id}/customer-confirmation", response_model=ConfirmationEnvelope)
def get_customer_confirmation(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                              db: DbSession) -> ConfirmationEnvelope:
    """Read-only for the worker: `confirmation` is null until evidence is
    submitted."""
    job = load_owned_job(db, job_id, identity)
    row = completion.confirmation_for(db, job.id)
    return ConfirmationEnvelope(confirmation=ConfirmationResponse.from_row(row, job.customer_name) if row else None)


@router.get("/{job_id}/quality-review", response_model=QualityEnvelope)
def get_quality_review(job_id: str, identity: CurrentWorker, _: CurrentWorkerRecord,
                       db: DbSession) -> QualityEnvelope:
    """Read-only for the worker: the review (null until the customer
    confirms) and any quality issues raised against the job."""
    job = load_owned_job(db, job_id, identity)
    review = completion.review_for(db, job.id)
    return QualityEnvelope(
        review=QualityReviewResponse.from_row(review) if review else None,
        issues=[QualityIssueResponse.from_row(i) for i in completion.issues_for(db, job.id)],
    )
