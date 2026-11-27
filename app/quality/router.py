"""Phase 2.1: the Quality Reviewer's API — reads for review and the decision.

    GET  /api/v1/quality/jobs                  the review queue (pending reviews)
    GET  /api/v1/quality/jobs/{job_id}         the review packet of one job
    POST /api/v1/quality/jobs/{job_id}/review  pass / fail (existing rules)

Production routes (Microsoft Entra ID staff with the `quality_reviewer`
grant only — `require_role(QUALITY)` in the staff realm). The two reads also
exist under `/api/v1/dev/quality/...` for local development (dev
`dev-quality:` tokens); the dev decision route stays
`/api/v1/dev/quality/jobs/{id}/review` (`app/dev/decisions_router.py`).

Scope — "the job necessary for the review": a job is readable here only once a
quality review exists for it (the customer confirmed the service, which opens
the PENDING review — `record_customer_decision`). Any other job is 404, as if
it did not exist. There is no per-reviewer assignment in the domain, so any
Quality Reviewer may read any job that is under or past quality review.

Redaction — no unrestricted customer personal data: the customer's name, id,
address, coordinates and free-text instructions are never returned; only
the area (locality) and the service context are. Event history omits the
customer's id and event metadata other than a decision reason (arrival
coordinates, for instance, are never exposed).

Evidence: the stored `reference` and metadata exactly as the worker submitted
them; no photo URL is ever embedded here. Phase 2.5B: a server-verified
photo's reference is `evidence:<upload id>`, and a reviewer obtains a
short-lived, audited signed URL for it from
`POST /quality/jobs/{job_id}/evidence/{evidence_id}/access`
(`app/evidence/router.py`); legacy placeholders (`mock://...`) have no photo.

Decision: the existing `record_quality_decision` — QUALITY_REVIEW → COMPLETED
(pass) or → RE_CLEAN_REQUIRED with an OPEN quality issue (fail, reason
required). The reviewer recorded is the staff id. Unlike the dev route, the
response carries the redacted job, not the full job record.

Phase 2.4C re-cleans: the job summary names the job a follow-up re-cleans
(`re_clean_of_job_id`), and a follow-up's packet carries `re_clean_history` —
each earlier job of its chain (oldest first) with its review, issues and
evidence, redacted the same way (D22). A follow-up passes only with
verifiable evidence (409 `evidence_not_verifiable`, `app/reclean/evidence.py`).
"""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, field_serializer
from sqlalchemy import func, select

from app.auth.dev_actors import QualityActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.jobs import completion
from app.jobs.completion_models import QualityReview
from app.jobs.completion_schemas import (
    ChecklistItemResponse, EvidenceResponse, QualityDecision, QualityIssueResponse, QualityReviewResponse,
)
from app.jobs.enums import CustomerConfirmationStatus, QualityReviewStatus
from app.jobs.events import ActorType, events_for
from app.jobs.models import Job
from app.reclean.chain import ancestors
from app.reclean.dependencies import AppEvidenceVerifier, EvidenceRequiredForAllJobs
from app.workers.dependencies import DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/quality", tags=["quality"])  # production (staff realm)
dev_router = APIRouter(prefix="/dev/quality", tags=["dev quality"])  # reads only; dev realm

# The only event metadata a reviewer sees: a decision's reason.
_VISIBLE_METADATA = ("reason",)


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    from datetime import UTC

    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class QualityJobSummary(BaseModel):
    """The job as a reviewer needs it — no customer identity or location
    beyond the area."""

    id: str
    status: str
    service_category: str
    package_name: str
    area: str
    scheduled_at: datetime
    estimated_duration_minutes: int
    assigned_worker_id: str | None
    assigned_worker_name: str | None
    updated_at: datetime
    # Phase 2.4C: the job a follow-up re-clean re-cleans; null otherwise.
    re_clean_of_job_id: str | None

    @field_serializer("scheduled_at", "updated_at")
    def _as_utc(self, value: datetime) -> str | None:
        return _utc(value)

    @classmethod
    def of(cls, job: Job, worker_name: str | None) -> "QualityJobSummary":
        return cls(id=job.id, status=job.status, service_category=job.service_category,
                   package_name=job.package_name, area=job.area, scheduled_at=job.scheduled_at,
                   estimated_duration_minutes=job.estimated_duration_minutes,
                   assigned_worker_id=job.assigned_worker_id, assigned_worker_name=worker_name,
                   updated_at=job.updated_at, re_clean_of_job_id=job.re_clean_of_job_id)


class QualityConfirmation(BaseModel):
    """The customer's confirmation / reported issue, without the customer's identity."""

    status: CustomerConfirmationStatus
    requested_at: datetime
    decided_at: datetime | None
    reason: str | None  # the customer's own decline reason ("Report an issue")

    @field_serializer("requested_at", "decided_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return _utc(value)


class QualityHistoryEvent(BaseModel):
    event_type: str
    from_status: str | None
    to_status: str | None
    actor_type: str
    # Staff / worker ids; never the customer's id.
    actor_id: str | None
    created_at: datetime
    metadata: dict[str, Any] | None

    @field_serializer("created_at")
    def _as_utc(self, value: datetime) -> str | None:
        return _utc(value)


class QualityReCleanStep(BaseModel):
    """One earlier job of a follow-up's re-clean chain (Phase 2.4C)."""

    job_id: str
    status: str
    review: QualityReviewResponse | None
    issues: list[QualityIssueResponse]
    evidence: list[EvidenceResponse]


class QualityReviewPacket(BaseModel):
    job: QualityJobSummary
    checklist: list[ChecklistItemResponse]
    evidence: list[EvidenceResponse]
    confirmation: QualityConfirmation | None
    review: QualityReviewResponse
    issues: list[QualityIssueResponse]
    history: list[QualityHistoryEvent]
    # Phase 2.4C: the earlier jobs of a follow-up's chain, oldest first; empty otherwise.
    re_clean_history: list[QualityReCleanStep]


class QualityQueueItem(BaseModel):
    job: QualityJobSummary
    review: QualityReviewResponse


class QualityQueue(BaseModel):
    items: list[QualityQueueItem]
    limit: int
    offset: int
    total: int
    has_more: bool


class QualityDecisionResult(BaseModel):
    job: QualityJobSummary
    review: QualityReviewResponse
    issue: QualityIssueResponse | None


def _worker_name(db: DbSession, job: Job) -> str | None:
    if job.assigned_worker_id is None:
        return None
    return db.scalar(select(Worker.name).where(Worker.id == job.assigned_worker_id))


def _reviewable(db: DbSession, job_id: str) -> tuple[Job, QualityReview]:
    """The job and its quality review; 404 for any job without one (it is
    outside the reviewer's scope, and its existence is not disclosed)."""
    job = db.get(Job, job_id)
    review = completion.review_for(db, job_id) if job is not None else None
    if job is None or review is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No quality review exists for this job.")
    return job, review


def reviewable_job(db: DbSession, job_id: str) -> Job:
    """Phase 2.5B: the reviewer's job scope for signed evidence reads (404 otherwise)."""
    return _reviewable(db, job_id)[0]


def _history(db: DbSession, job: Job) -> list[QualityHistoryEvent]:
    events = []
    for event in events_for(db, job.id):
        details = event.details or {}
        visible = {key: details[key] for key in _VISIBLE_METADATA if details.get(key) is not None}
        events.append(QualityHistoryEvent(
            event_type=event.event_type, from_status=event.from_status, to_status=event.to_status,
            actor_type=event.actor_type,
            actor_id=None if event.actor_type == ActorType.CUSTOMER.value else event.actor_id,
            created_at=event.created_at, metadata=visible or None))
    return events


Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def review_queue(_: QualityActor, db: DbSession, limit: Limit = 50, offset: Offset = 0) -> QualityQueue:
    """Jobs whose quality review is PENDING (status QUALITY_REVIEW), oldest
    review first."""
    pending = select(QualityReview, Job).join(Job, Job.id == QualityReview.job_id).where(
        QualityReview.status == QualityReviewStatus.PENDING.value)
    total = db.scalar(select(func.count()).select_from(pending.subquery())) or 0
    rows = db.execute(pending.order_by(QualityReview.created_at, QualityReview.id).limit(limit).offset(offset)).all()
    items = [QualityQueueItem(job=QualityJobSummary.of(job, _worker_name(db, job)),
                              review=QualityReviewResponse.from_row(review)) for review, job in rows]
    return QualityQueue(items=items, limit=limit, offset=offset, total=total, has_more=offset + len(items) < total)


def review_packet(job_id: str, _: QualityActor, db: DbSession) -> QualityReviewPacket:
    """Everything needed to review one job: the redacted job, the submitted
    checklist and evidence, the customer's confirmation or reported issue,
    the review, its quality issues and the redacted history."""
    job, review = _reviewable(db, job_id)
    confirmation = completion.confirmation_for(db, job.id)
    return QualityReviewPacket(
        job=QualityJobSummary.of(job, _worker_name(db, job)),
        checklist=[ChecklistItemResponse.from_row(row) for row in completion.checklist_rows(db, job.id)],
        evidence=[EvidenceResponse.from_row(row) for row in completion.evidence_rows(db, job.id)],
        confirmation=QualityConfirmation(
            status=CustomerConfirmationStatus(confirmation.status), requested_at=confirmation.requested_at,
            decided_at=confirmation.decided_at, reason=confirmation.note) if confirmation else None,
        review=QualityReviewResponse.from_row(review),
        issues=[QualityIssueResponse.from_row(issue) for issue in completion.issues_for(db, job.id)],
        history=_history(db, job),
        re_clean_history=[_re_clean_step(db, earlier) for earlier in reversed(ancestors(db, job))],
    )


def _re_clean_step(db: DbSession, job: Job) -> QualityReCleanStep:
    review = completion.review_for(db, job.id)
    return QualityReCleanStep(
        job_id=job.id, status=job.status, review=QualityReviewResponse.from_row(review) if review else None,
        issues=[QualityIssueResponse.from_row(issue) for issue in completion.issues_for(db, job.id)],
        evidence=[EvidenceResponse.from_row(row) for row in completion.evidence_rows(db, job.id)],
    )


def review_job(job_id: str, body: QualityDecision, actor: QualityActor, db: DbSession,
               now: Now, verifier: AppEvidenceVerifier,
               evidence_required: EvidenceRequiredForAllJobs) -> QualityDecisionResult:
    """`passed`: QUALITY_REVIEW → COMPLETED. `failed` (reason required):
    QUALITY_REVIEW → RE_CLEAN_REQUIRED with a linked OPEN quality issue.
    404 outside the reviewer's scope; 409 when no review is pending or the
    job is not in QUALITY_REVIEW (nothing written); 422 invalid body."""
    job, _review = _reviewable(db, job_id)
    review, issue = completion.record_quality_decision(
        db, job, passed=body.result == "passed", reason=body.reason, issue_type=body.issue_type,
        reviewer_id=actor.subject, now=now, evidence_verifier=verifier,
        require_evidence_for_all_jobs=evidence_required,
    )
    return QualityDecisionResult(job=QualityJobSummary.of(job, _worker_name(db, job)),
                                 review=QualityReviewResponse.from_row(review),
                                 issue=QualityIssueResponse.from_row(issue) if issue else None)


for _router in (router, dev_router):
    _router.add_api_route("/jobs", review_queue, methods=["GET"], response_model=QualityQueue)
    _router.add_api_route("/jobs/{job_id}", review_packet, methods=["GET"], response_model=QualityReviewPacket)
# The production decision; in development the existing /dev/quality/jobs/{id}/review is kept unchanged.
router.add_api_route("/jobs/{job_id}/review", review_job, methods=["POST"], response_model=QualityDecisionResult)
