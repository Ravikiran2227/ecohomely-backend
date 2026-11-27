"""Instant Cycle 4: worker activation routes (INSTANT_WORKER_ACTIVATION_ENABLED;
absent — 404 — while off). Operations only; re-mounted at /operations/...

    GET  /dev/operations/workers/{worker_id}/activation
    POST /dev/operations/workers/{worker_id}/activation   {"active": bool, "reason"?: str}
    GET  /dev/operations/workers/{worker_id}/onboarding   application (if any) + activation
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, StringConstraints, field_serializer
from sqlalchemy import select

from app.activation import service
from app.activation.models import WorkerStatusEvent
from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.workers.dependencies import DbSession

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def _utc(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class StatusEventResponse(BaseModel):
    event_type: str
    reason: str | None
    actor_id: str
    created_at: datetime

    @field_serializer("created_at")
    def _at(self, value: datetime) -> str:
        return _utc(value)

    @classmethod
    def of(cls, e: WorkerStatusEvent) -> "StatusEventResponse":
        return cls(event_type=e.event_type, reason=e.reason, actor_id=e.actor_id, created_at=e.created_at)


class ActivationResponse(BaseModel):
    worker_id: str
    active: bool
    dispatch_ready: bool
    missing: list[str]
    open_job_ids: list[str]
    events: list[StatusEventResponse]

    @classmethod
    def of(cls, a: service.Activation) -> "ActivationResponse":
        return cls(worker_id=a.worker.id, active=a.worker.active, dispatch_ready=a.dispatch_ready, missing=a.missing,
                   open_job_ids=a.open_job_ids, events=[StatusEventResponse.of(e) for e in a.events])


class ActivationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool
    reason: Reason | None = None


class WorkerOnboardingResponse(BaseModel):
    application: dict[str, Any] | None
    activation: ActivationResponse


dev_operations_router = APIRouter(prefix="/dev/operations/workers", tags=["dev operations"])


@dev_operations_router.get("/{worker_id}/activation", response_model=ActivationResponse)
def get_activation(worker_id: str, _: OperationsActor, db: DbSession) -> ActivationResponse:
    return ActivationResponse.of(service.view(db, worker_id))


@dev_operations_router.post("/{worker_id}/activation", response_model=ActivationResponse)
def set_activation(worker_id: str, body: ActivationRequest, actor: OperationsActor, db: DbSession,
                   now: Now) -> ActivationResponse:
    """422 `reason_required` (deactivation); 409 `worker_has_open_jobs`; repeating the current state is a no-op."""
    return ActivationResponse.of(service.set_active(db, worker_id, body.active, actor_id=actor.subject,
                                                    reason=body.reason, now=now))


@dev_operations_router.get("/{worker_id}/onboarding", response_model=WorkerOnboardingResponse)
def get_onboarding(worker_id: str, request: Request, _: OperationsActor, db: DbSession) -> WorkerOnboardingResponse:
    """The worker's onboarding story in one place: the KYC application that
    created it (null for workers created before Cycle 3) and its activation history."""
    from app.onboarding.models import WorkerApplication
    from app.onboarding.router import _ops_view

    activation = service.view(db, worker_id)
    application = db.scalar(select(WorkerApplication).where(WorkerApplication.worker_id == worker_id))
    return WorkerOnboardingResponse(
        application=_ops_view(request, db, application).model_dump(mode="json") if application else None,
        activation=ActivationResponse.of(activation))
