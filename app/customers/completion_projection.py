"""Customer-safe completion view and decision (Module 55D).

The evidence SUMMARY the customer reviews before confirming, and whether a
decision is open — both read from the existing Module 23 rows, never raw:

- Evidence: when the worker submitted it (`jobs.evidence_submitted_at`) and
  how many references of each type exist. No evidence id, reference
  (placeholder `mock://…`, a future storage key), per-item time, worker id
  or worker note. No media exists; none is implied.
- Checklist: the submitted items' catalog titles and whether each was
  completed. No item id, instruction, worker note or required flag.
- Confirmation: `pending` / `declined` / `confirmed`, when it was requested
  and decided, the customer's OWN decline reason, and `can_decide` — the
  exact guard of `record_customer_decision` (EVIDENCE_SUBMITTED with a
  confirmation not yet confirmed), so the app never infers it from a stage.

Nothing exists before evidence is submitted: both sections are null.
"""

from collections import Counter
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, field_serializer
from sqlalchemy.orm import Session

from app.customers.booking_schemas import CustomerBookingDetail
from app.jobs import completion
from app.jobs.completion_models import CustomerConfirmation
from app.jobs.enums import CustomerConfirmationStatus, EvidenceType, JobStatus
from app.jobs.models import Job


def _utc(value: datetime) -> str:
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)  # naive values (SQLite) are UTC
    return aware.astimezone(UTC).isoformat()


class EvidenceCounts(BaseModel):
    before: int
    after: int
    other: int


class ChecklistItemSummary(BaseModel):
    title: str
    completed: bool


class CustomerEvidenceSummary(BaseModel):
    submitted_at: datetime
    counts: EvidenceCounts
    checklist: list[ChecklistItemSummary]

    @field_serializer("submitted_at")
    def _as_utc(self, value: datetime) -> str:
        return _utc(value)


class CustomerConfirmationView(BaseModel):
    status: Literal["pending", "declined", "confirmed"]
    can_decide: bool
    requested_at: datetime
    decided_at: datetime | None
    # The customer's own reason for their last decline.
    reason: str | None

    @field_serializer("requested_at", "decided_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return _utc(value) if value is not None else None


class CustomerCompletionResponse(BaseModel):
    evidence: CustomerEvidenceSummary | None
    confirmation: CustomerConfirmationView | None


class CustomerDecisionResult(BaseModel):
    """The decision's outcome, customer-safe: the booking as now projected
    and its completion view."""

    booking: CustomerBookingDetail
    completion: CustomerCompletionResponse


def can_decide(job: Job, confirmation: CustomerConfirmation | None) -> bool:
    """Mirrors `completion.record_customer_decision`'s preconditions."""
    return (JobStatus(job.status) == JobStatus.EVIDENCE_SUBMITTED and confirmation is not None
            and confirmation.status != CustomerConfirmationStatus.CONFIRMED.value)


def completion_view(db: Session, job: Job) -> CustomerCompletionResponse:
    evidence = None
    if job.evidence_submitted_at is not None:
        counts = Counter(row.evidence_type for row in completion.evidence_rows(db, job.id))
        evidence = CustomerEvidenceSummary(
            submitted_at=job.evidence_submitted_at,
            counts=EvidenceCounts(before=counts[EvidenceType.BEFORE.value], after=counts[EvidenceType.AFTER.value],
                                  other=counts[EvidenceType.OTHER.value]),
            checklist=[ChecklistItemSummary(title=row.title, completed=row.is_completed)
                       for row in completion.checklist_rows(db, job.id)],
        )
    row = completion.confirmation_for(db, job.id)
    confirmation = None
    if row is not None:
        confirmation = CustomerConfirmationView(
            status=CustomerConfirmationStatus(row.status).value, can_decide=can_decide(job, row),
            requested_at=row.requested_at, decided_at=row.decided_at,
            reason=row.note if row.status == CustomerConfirmationStatus.DECLINED.value else None,
        )
    return CustomerCompletionResponse(evidence=evidence, confirmation=confirmation)
