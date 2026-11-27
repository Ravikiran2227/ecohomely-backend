"""Operations dispatch decision context (Module 48) — DEVELOPMENT/OPERATIONS ONLY.

GET /dev/operations/jobs/{job_id}/dispatch-context explains what dispatch
would decide for one job, for the Management App, without doing anything.

It is NOT the existing `POST /dev/dispatch/jobs/{id}/preview`: that one
runs `reconcile` first (lazy offer expiry, reopening, commit). This route
calls `DispatchService.dispatch_context`, which applies the same job guard
and the same candidate evaluation and ranking to the job as stored, with
SELECTs only. No rule is evaluated here. Mounted only with dev auth;
`dev-operations:<id>` tokens only."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_serializer

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.core.clock import Now
from app.dispatch.router import CandidateResponse
from app.dispatch.service import NOT_DISPATCHABLE_MESSAGE, Candidate, DispatchService
from app.jobs.enums import JobStatus
from app.offers.models import JobOffer
from app.offers.schemas import OfferResponse
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev/operations/jobs", tags=["dev operations"])


class ContextCandidateResponse(CandidateResponse):
    """The preview's candidate, plus the schedule results it already
    evaluated (Modules 36/37). null: the schedule was not evaluated."""

    scheduled_at_start: bool | None
    schedule_covers_window: bool | None

    @classmethod
    def of(cls, c: Candidate) -> "ContextCandidateResponse":
        return cls(**dict(CandidateResponse.of(c)), scheduled_at_start=c.scheduled,
                   schedule_covers_window=c.schedule_covers_window)


class PendingOfferResponse(OfferResponse):
    # Past `expires_at` but still PENDING: the next dispatch write expires it.
    due: bool


class DispatchContextResponse(BaseModel):
    job_id: str
    job_status: JobStatus
    assigned_worker_id: str | None
    service_category: str
    # null: no territory filter (Module 30).
    territory_id: str | None
    # The service window the schedule is checked over (Module 37).
    scheduled_at: datetime
    estimated_duration_minutes: int
    # The server time every time-based result was evaluated at.
    evaluated_at: datetime
    # The optional operator filter applied, as in the preview.
    workforce_type: WorkforceType | None
    # The existing job guard: READY_FOR_DISPATCH, unassigned, no PENDING offer.
    dispatchable: bool
    # null when dispatchable; else the existing dispatch conflict message.
    reason: str | None
    pending_offers: list[PendingOfferResponse]
    # The dispatch write would reconcile first (expire due offers / reopen
    # the job), so its decision may differ from this stored-state one.
    reconciliation_pending: bool
    # null: not dispatchable, so no candidate was evaluated (as in the
    # preview). Otherwise every worker, ranked; empty `exclusion_reasons`
    # means the worker can receive the job.
    candidates: list[ContextCandidateResponse] | None

    @field_serializer("scheduled_at", "evaluated_at")
    def _as_utc(self, value: datetime) -> str:
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()


def _pending(offer: JobOffer, due: set[str]) -> PendingOfferResponse:
    return PendingOfferResponse(**dict(OfferResponse.from_offer(offer)), due=offer.id in due)


@router.get("/{job_id}/dispatch-context", response_model=DispatchContextResponse)
def dispatch_context(job_id: str, request: Request, _: OperationsActor, db: DbSession, now: Now,
                     workforce_type: Annotated[WorkforceType | None, Query()] = None) -> DispatchContextResponse:
    """Read-only dispatch decision context; 404 `not_found` for an unknown job."""
    context = DispatchService.from_settings(db, now, request.app.state.settings).dispatch_context(job_id, workforce_type)
    job = context.job
    return DispatchContextResponse(
        job_id=job.id, job_status=JobStatus(job.status), assigned_worker_id=job.assigned_worker_id,
        service_category=job.service_category, territory_id=job.territory_id, scheduled_at=job.scheduled_at,
        estimated_duration_minutes=job.estimated_duration_minutes, evaluated_at=now, workforce_type=workforce_type,
        dispatchable=context.dispatchable, reason=None if context.dispatchable else NOT_DISPATCHABLE_MESSAGE,
        pending_offers=[_pending(o, context.due_offer_ids) for o in context.pending_offers],
        reconciliation_pending=context.reconciliation_pending,
        candidates=None if context.candidates is None else [ContextCandidateResponse.of(c)
                                                             for c in context.candidates],
    )
