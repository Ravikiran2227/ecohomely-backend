"""Phase 2.8D: scope-change API contracts.

Workers see their own requests with the decision and its reason (the owner
decided the rejection reason is shown to the worker), but never a staff
identity. Operations see the full record and audit history. No financial
field exists in any contract."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from app.scope_changes.models import (
    ScopeChange, ScopeChangeEvent, ScopeChangePriority, ScopeChangeStatus, ScopeChangeType,
)

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite returns naive UTC
    return aware.astimezone(UTC).isoformat()


class _Times(BaseModel):
    @field_serializer("*", when_used="always", check_fields=False)
    def _times_as_utc(self, value: Any) -> Any:
        return _utc(value) if isinstance(value, datetime) else value


# --- Requests ------------------------------------------------------------------------------------------------


class ScopeChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    change_type: ScopeChangeType
    priority: ScopeChangePriority
    title: Title
    description: LongText
    requested_scope: LongText
    requested_quantity: Annotated[int, Field(strict=True, ge=1, le=10_000)] | None = None


class ScopeChangeDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    reason: Reason | None = None


# --- Responses -----------------------------------------------------------------------------------------------


class WorkerScopeChangeSummary(_Times):
    id: str
    job_id: str
    change_type: ScopeChangeType
    priority: ScopeChangePriority
    status: ScopeChangeStatus
    title: str
    description: str
    original_scope: str
    requested_scope: str
    requested_quantity: int | None
    created_at: datetime
    updated_at: datetime
    decided_at: datetime | None
    decision_reason: str | None

    @classmethod
    def of(cls, change: ScopeChange) -> "WorkerScopeChangeSummary":
        return cls(id=change.id, job_id=change.job_id, change_type=ScopeChangeType(change.change_type),
                   priority=ScopeChangePriority(change.priority), status=ScopeChangeStatus(change.status),
                   title=change.title, description=change.description, original_scope=change.original_scope,
                   requested_scope=change.requested_scope, requested_quantity=change.requested_quantity,
                   created_at=change.created_at, updated_at=change.updated_at, decided_at=change.decided_at,
                   decision_reason=change.decision_reason)


class WorkerHistoryEntry(_Times):
    """The request and the decision; no actor identity."""

    event_type: str
    from_status: str | None
    to_status: str | None
    created_at: datetime


class WorkerScopeChangeResponse(WorkerScopeChangeSummary):
    history: list[WorkerHistoryEntry]

    @classmethod
    def build(cls, change: ScopeChange, events: list[ScopeChangeEvent]) -> "WorkerScopeChangeResponse":
        return cls(**WorkerScopeChangeSummary.of(change).model_dump(),
                   history=[WorkerHistoryEntry(event_type=e.event_type, from_status=e.from_status,
                                               to_status=e.to_status, created_at=e.created_at) for e in events])


class WorkerScopeChangeList(BaseModel):
    items: list[WorkerScopeChangeSummary]
    limit: int
    offset: int
    total: int
    has_more: bool


class OperationsScopeChangeSummary(WorkerScopeChangeSummary):
    worker_id: str

    @classmethod
    def of(cls, change: ScopeChange) -> "OperationsScopeChangeSummary":  # type: ignore[override]
        return cls(**WorkerScopeChangeSummary.of(change).model_dump(), worker_id=change.worker_id)


class OperationsHistoryEntry(_Times):
    id: int
    event_type: str
    from_status: str | None
    to_status: str | None
    actor_type: str
    actor_id: str
    details: dict[str, Any] | None
    created_at: datetime


class OperationsScopeChangeResponse(OperationsScopeChangeSummary):
    job_status: str
    history: list[OperationsHistoryEntry]
    # The decisions still possible: both while pending, none afterwards.
    allowed_decisions: list[str]

    @classmethod
    def build(cls, change: ScopeChange, job_status: str,
              events: list[ScopeChangeEvent]) -> "OperationsScopeChangeResponse":
        pending = change.status == ScopeChangeStatus.PENDING.value
        return cls(**OperationsScopeChangeSummary.of(change).model_dump(), job_status=job_status,
                   history=[OperationsHistoryEntry(id=e.id, event_type=e.event_type, from_status=e.from_status,
                                                   to_status=e.to_status, actor_type=e.actor_type,
                                                   actor_id=e.actor_id, details=e.details, created_at=e.created_at)
                            for e in events],
                   allowed_decisions=["approved", "rejected"] if pending else [])


class OperationsScopeChangeList(BaseModel):
    items: list[OperationsScopeChangeSummary]
    limit: int
    offset: int
    total: int
    has_more: bool
