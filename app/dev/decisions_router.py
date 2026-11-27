"""DEVELOPMENT/TEST ONLY: the customer's confirmation decision and the
quality reviewer's decision — the backend boundary the Worker App's dev
simulators drive in remote mode. Mounted only when dev auth is active.

These are the only routes that move a job past EVIDENCE_SUBMITTED, and
they accept only customer/quality principals (`app/auth/dev_actors.py`);
a worker token is 403 here, so a worker can never confirm or pass their
own job.
"""

from fastapi import APIRouter

from app.auth.dev_actors import CustomerActor, QualityActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.jobs import completion
from app.jobs.completion_schemas import (
    ConfirmationResponse, CustomerDecision, CustomerDecisionResponse, QualityDecision,
    QualityDecisionResponse, QualityIssueResponse, QualityReviewResponse,
)
from app.jobs.schemas import JobResponse
from app.jobs.transitions import load_job
from app.reclean.dependencies import AppEvidenceVerifier, EvidenceRequiredForAllJobs
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev", tags=["dev decisions"])


@router.post("/customer/jobs/{job_id}/confirmation", response_model=CustomerDecisionResponse)
def decide_confirmation(job_id: str, body: CustomerDecision, actor: CustomerActor, db: DbSession,
                        now: Now) -> CustomerDecisionResponse:
    """`confirmed`: EVIDENCE_SUBMITTED -> CUSTOMER_CONFIRMATION -> QUALITY_REVIEW.
    `declined` (reason required): recorded; the job stays EVIDENCE_SUBMITTED.
    403 unless the token is this job's customer."""
    job = load_job(db, job_id)
    if actor.subject != job.id:
        raise ApiError(ErrorCode.FORBIDDEN, "Only this job's customer may confirm it.")
    confirmation = completion.record_customer_decision(
        db, job, confirmed=body.decision == "confirmed", reason=body.reason, now=now
    )
    return CustomerDecisionResponse(
        job=JobResponse.from_job(job),
        confirmation=ConfirmationResponse.from_row(confirmation, job.customer_name),
    )


@router.post("/quality/jobs/{job_id}/review", response_model=QualityDecisionResponse)
def decide_quality(job_id: str, body: QualityDecision, actor: QualityActor, db: DbSession,
                   now: Now, verifier: AppEvidenceVerifier,
                   evidence_required: EvidenceRequiredForAllJobs) -> QualityDecisionResponse:
    """`passed`: QUALITY_REVIEW -> COMPLETED. `failed` (reason required):
    QUALITY_REVIEW -> RE_CLEAN_REQUIRED with a linked OPEN quality issue.
    A re-clean's pass needs verifiable evidence (409 `evidence_not_verifiable`)."""
    job = load_job(db, job_id)
    review, issue = completion.record_quality_decision(
        db, job, passed=body.result == "passed", reason=body.reason, issue_type=body.issue_type,
        reviewer_id=actor.subject, now=now, evidence_verifier=verifier,
        require_evidence_for_all_jobs=evidence_required,
    )
    return QualityDecisionResponse(
        job=JobResponse.from_job(job),
        review=QualityReviewResponse.from_row(review),
        issue=QualityIssueResponse.from_row(issue) if issue else None,
    )
