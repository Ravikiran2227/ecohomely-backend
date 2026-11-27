"""Request/response bodies for the completion flow (Module 23). Responses
map field-for-field to the Worker App models of the same name."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer, model_validator

from app.jobs.checklist_catalog import ChecklistTemplateItem
from app.jobs.completion_models import (
    CustomerConfirmation, JobChecklistItem, JobEvidence, QualityIssue, QualityReview,
)
from app.jobs.enums import (
    CustomerConfirmationStatus, EvidenceType, QualityIssueStatus, QualityIssueType,
    QualityReviewStatus,
)
from app.jobs.schemas import JobResponse


def _as_utc(value: datetime) -> str:
    # Always emit an explicit offset; naive values (SQLite) are UTC.
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


UtcDateTime = Annotated[datetime, PlainSerializer(_as_utc, return_type=str)]



def _blank_to_none(value: str | None) -> str | None:
    """Trims; a present-but-blank value is treated as absent."""
    if value is None:
        return None
    return value.strip() or None


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value.strip()


OptionalText = Annotated[str | None, Field(default=None, max_length=2000), AfterValidator(_blank_to_none)]


# --- Checklist -------------------------------------------------------------


class ChecklistItemSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(min_length=1, max_length=64)
    completed: bool
    notes: OptionalText = None


class ChecklistSubmission(BaseModel):
    """The worker's checklist state. The server decides which items are
    required (its catalog) — there is no client "all complete" flag."""

    model_config = ConfigDict(extra="forbid")

    items: list[ChecklistItemSubmission] = Field(min_length=1, max_length=100)


class ChecklistItemResponse(BaseModel):
    id: str
    title: str
    instruction: str | None
    is_required: bool
    is_completed: bool
    completed_at: UtcDateTime | None
    notes: str | None

    @classmethod
    def from_row(cls, row: JobChecklistItem) -> "ChecklistItemResponse":
        return cls(id=row.item_id, title=row.title, instruction=row.instruction,
                   is_required=row.is_required, is_completed=row.is_completed,
                   completed_at=row.completed_at, notes=row.notes)

    @classmethod
    def from_template(cls, item: ChecklistTemplateItem) -> "ChecklistItemResponse":
        return cls(id=item.id, title=item.title, instruction=item.instruction,
                   is_required=item.is_required, is_completed=False, completed_at=None, notes=None)


class ChecklistResponse(BaseModel):
    job_id: str
    # False until the worker submits; items are then the stored record.
    submitted: bool
    items: list[ChecklistItemResponse]


class ChecklistSubmitResponse(BaseModel):
    job: JobResponse
    checklist: ChecklistResponse


# --- Evidence --------------------------------------------------------------


# Phase 2.5B: the server writes `evidence:<upload id>` for verified uploads;
# a client can never submit a reference in that namespace.
RESERVED_REFERENCE_PREFIX = "evidence:"


class EvidenceSubmissionItem(BaseModel):
    """Exactly one of `reference` (legacy: a client string such as a
    `mock://` placeholder, never verifiable) or `upload_id` (a verified
    upload, Phase 2.5B — its capture time is the server's, so `captured_at`
    must be omitted)."""

    model_config = ConfigDict(extra="forbid")

    type: EvidenceType
    reference: Annotated[str | None, Field(default=None, min_length=1, max_length=500),
                         AfterValidator(lambda v: None if v is None else _non_blank(v))] = None
    upload_id: Annotated[str | None, Field(default=None, min_length=1, max_length=64)] = None
    captured_at: datetime | None = None
    note: OptionalText = None

    @model_validator(mode="after")
    def _one_source(self) -> "EvidenceSubmissionItem":
        if (self.reference is None) == (self.upload_id is None):
            raise ValueError("exactly one of reference or upload_id is required")
        if self.reference is not None and self.reference.lower().startswith(RESERVED_REFERENCE_PREFIX):
            raise ValueError(f"references starting with '{RESERVED_REFERENCE_PREFIX}' are reserved")
        if self.upload_id is not None and self.captured_at is not None:
            raise ValueError("captured_at is set by the server for uploaded photos")
        return self


class EvidenceSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[EvidenceSubmissionItem] = Field(min_length=1, max_length=50)


class EvidenceResponse(BaseModel):
    id: str
    job_id: str
    type: EvidenceType
    reference: str
    captured_at: UtcDateTime
    worker_id: str
    note: str | None

    @classmethod
    def from_row(cls, row: JobEvidence) -> "EvidenceResponse":
        return cls(id=row.id, job_id=row.job_id, type=EvidenceType(row.evidence_type),
                   reference=row.reference, captured_at=row.captured_at,
                   worker_id=row.worker_id, note=row.note)


class EvidenceListResponse(BaseModel):
    items: list[EvidenceResponse]


class EvidenceSubmitResponse(BaseModel):
    job: JobResponse
    evidence: list[EvidenceResponse]


# --- Customer confirmation -------------------------------------------------


class ConfirmationResponse(BaseModel):
    id: str
    job_id: str
    customer_name: str
    status: CustomerConfirmationStatus
    requested_at: UtcDateTime
    decided_at: UtcDateTime | None
    note: str | None

    @classmethod
    def from_row(cls, row: CustomerConfirmation, customer_name: str) -> "ConfirmationResponse":
        return cls(id=row.id, job_id=row.job_id, customer_name=customer_name,
                   status=CustomerConfirmationStatus(row.status), requested_at=row.requested_at,
                   decided_at=row.decided_at, note=row.note)


class ConfirmationEnvelope(BaseModel):
    confirmation: ConfirmationResponse | None


class CustomerDecision(BaseModel):
    """`declined` requires a non-blank `reason`."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["confirmed", "declined"]
    reason: OptionalText = None

    @model_validator(mode="after")
    def _decline_needs_reason(self) -> "CustomerDecision":
        if self.decision == "declined" and self.reason is None:
            raise ValueError("a reason is required to decline")
        return self


class CustomerDecisionResponse(BaseModel):
    job: JobResponse
    confirmation: ConfirmationResponse


# --- Quality ---------------------------------------------------------------


class QualityIssueResponse(BaseModel):
    id: str
    job_id: str
    issue_type: QualityIssueType
    status: QualityIssueStatus
    description: str
    created_at: UtcDateTime
    resolved_at: UtcDateTime | None
    resolution_note: str | None

    @classmethod
    def from_row(cls, row: QualityIssue) -> "QualityIssueResponse":
        return cls(id=row.id, job_id=row.job_id, issue_type=QualityIssueType(row.issue_type),
                   status=QualityIssueStatus(row.status), description=row.description,
                   created_at=row.created_at, resolved_at=row.resolved_at,
                   resolution_note=row.resolution_note)


class QualityReviewResponse(BaseModel):
    id: str
    job_id: str
    reviewer_id: str | None
    status: QualityReviewStatus
    created_at: UtcDateTime
    reviewed_at: UtcDateTime | None
    note: str | None
    issue_id: str | None

    @classmethod
    def from_row(cls, row: QualityReview) -> "QualityReviewResponse":
        return cls(id=row.id, job_id=row.job_id, reviewer_id=row.reviewer_id,
                   status=QualityReviewStatus(row.status), created_at=row.created_at,
                   reviewed_at=row.reviewed_at, note=row.note, issue_id=row.issue_id)


class QualityEnvelope(BaseModel):
    review: QualityReviewResponse | None
    issues: list[QualityIssueResponse]


class QualityDecision(BaseModel):
    """`failed` requires a non-blank `reason`; it raises a quality issue of
    `issue_type` (default `re_clean_required`, as in the app)."""

    model_config = ConfigDict(extra="forbid")

    result: Literal["passed", "failed"]
    reason: OptionalText = None
    issue_type: QualityIssueType = QualityIssueType.RE_CLEAN_REQUIRED

    @model_validator(mode="after")
    def _failure_needs_reason(self) -> "QualityDecision":
        if self.result == "failed" and self.reason is None:
            raise ValueError("a reason is required to fail a quality review")
        return self


class QualityDecisionResponse(BaseModel):
    job: JobResponse
    review: QualityReviewResponse
    issue: QualityIssueResponse | None
