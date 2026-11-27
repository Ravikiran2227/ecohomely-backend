"""S1-T2 (PROPOSED contract R1 section 1, E-140): the staff list of SCHEDULED bookings.

    GET /operations/scheduled-jobs?from=&to=&pincode=&status=&limit=&offset=

Path note: the PROPOSED `/operations/jobs/scheduled` would be captured by the existing `GET /operations/jobs/{job_id}`
(the mapped read route comes first), so the list lives at `/operations/scheduled-jobs` (reported to Session P).

Staff only: IO, SA, AU (read) and a DH as head of Instant Services Operations (D4). Read-only. No customer data at all
(no name, phone or address): the booking reference stands for the customer. Each row carries the times the server works
with: `release_at` (enters the Dispatch Queue, INSTANT_SCHEDULED_RELEASE_HOURS before start) and `auto_cancel_at`
(cancelled with a full refund if still without a partner, INSTANT_SCHEDULED_NO_PARTNER_CANCEL_MINUTES before start;
null once a partner holds it). Only while INSTANT_SCHEDULED_BOOKING_ENABLED (else 404)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime
from sqlalchemy import func, select

from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.projection import booking_reference
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.workers.dependencies import DbSession

ListActor = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH, R.SA, R.AU))]
router = APIRouter(prefix="/operations/scheduled-jobs", tags=["operations"])


def _utc(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)


@router.get("")
def list_scheduled_jobs(
        actor: ListActor, db: DbSession, now: Now, request: Request,
        start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
        end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
        pincode: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{5}$")] = None,
        status: JobStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
    """`from`/`to` bound `scheduled_at` (default: now to now + 31 days; `to` must not be before `from`)."""
    settings = request.app.state.settings
    if not settings.instant_scheduled_booking_enabled:
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO, R.SA, R.AU}))
    low = _utc(start) if start is not None else now
    high = _utc(end) if end is not None else now + timedelta(days=31)
    if high < low:
        raise ApiError(ErrorCode.VALIDATION, "`to` is before `from`.", details={"reason": "range_invalid"})
    where = [Job.booking_timing == "scheduled", Job.scheduled_at >= low, Job.scheduled_at <= high]
    if pincode is not None:
        where.append(Job.service_pincode == pincode)
    if status is not None:
        where.append(Job.status == status.value)
    total = db.scalar(select(func.count()).select_from(Job).where(*where)) or 0
    jobs = db.scalars(select(Job).where(*where).order_by(Job.scheduled_at, Job.id).limit(limit).offset(offset))
    release = timedelta(hours=settings.instant_scheduled_release_hours)
    cancel = timedelta(minutes=settings.instant_scheduled_no_partner_cancel_minutes)
    open_statuses = {JobStatus.PAYMENT_PENDING.value, JobStatus.REQUESTED.value, JobStatus.VALIDATED.value,
                     JobStatus.READY_FOR_DISPATCH.value, JobStatus.OFFERED.value}
    items = []
    for job in jobs:
        at = _utc(job.scheduled_at)
        unassigned = job.assigned_worker_id is None and job.status in open_statuses
        items.append({
            "job_id": job.id, "reference": booking_reference(job.id), "status": job.status,
            "service_category": job.service_category, "package_name": job.package_name,
            "pincode": job.service_pincode, "area": job.area, "scheduled_at": at.isoformat(),
            "estimated_duration_minutes": job.estimated_duration_minutes,
            "release_at": (at - release).isoformat(),
            "auto_cancel_at": (at - cancel).isoformat() if unassigned else None,
            "partner_assigned": job.assigned_worker_id is not None,
        })
    return {"items": items, "limit": limit, "offset": offset, "total": total, "has_more": offset + len(items) < total}
