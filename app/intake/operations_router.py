"""Operations validation of customer jobs (Module 54) — DEVELOPMENT/OPERATIONS ONLY.

`POST /dev/operations/jobs/{job_id}/validate`: the one operations command
of customer intake. On the job as stored now, it runs every request check
and moves REQUESTED -> VALIDATED -> READY_FOR_DISPATCH in one transaction
(`app/customers/service.validate_customer_job`). It never dispatches: the
job then waits in the existing Dispatch Queue for an explicit dispatch.
Kept apart from the read-only Module 47A job router. `dev-operations:<id>`
tokens only."""

from datetime import timedelta

from fastapi import APIRouter, Request

from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.customers.service import validate_customer_job
from app.jobs.operations_router import OperationsJobResponse
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev/operations/jobs", tags=["dev operations"])


@router.post("/{job_id}/validate", response_model=OperationsJobResponse)
def validate_job(job_id: str, actor: OperationsActor, db: DbSession, now: Now,
                 request: Request) -> OperationsJobResponse:
    """No body. 200: the job, now READY_FOR_DISPATCH (events `validated`,
    `dispatch_ready`, by the system with `requested_by`). 404 unknown job.
    409 (nothing written, the job stays REQUESTED): `current_status` when
    it is no longer REQUESTED/unassigned, `validation_failures` (customer
    inactive, service unknown, schedule in the past, territory missing /
    inactive), or a concurrent change.

    S1-T2: a SCHEDULED booking more than INSTANT_SCHEDULED_RELEASE_HOURS (24) before its start stops at VALIDATED;
    the `scheduled_release` task moves it to READY_FOR_DISPATCH when its release window opens."""
    settings = getattr(request.app.state, "settings", None)
    window = (timedelta(hours=settings.instant_scheduled_release_hours)
              if settings is not None and settings.instant_scheduled_booking_enabled else None)
    job = validate_customer_job(db, job_id, actor.subject, now, release_window=window)
    db.flush()
    return OperationsJobResponse.of(job)
