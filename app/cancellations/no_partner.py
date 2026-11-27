"""T-M1b (decision D1, FIN-PAY-005): an ASAP booking nobody accepted is cancelled, and the customer is refunded in full.

`dispatch starts` is the job's LATEST dispatch start (G2: its `dispatch_ready` event, or a re-dispatch after a released
assignment; an expired or rejected offer does not restart it). When
`INSTANT_NO_PARTNER_CANCEL_MINUTES` (default 15) have passed and the job is still unassigned (`ready_for_dispatch` or
`offered`, no worker), the system cancels it with reason `no_partner_assigned`; the existing cancellation service
withdraws a pending offer and refunds everything captured (the advance), with no fee, through the payment provider.

Each job is its own transaction, so one failure never blocks another, and a job is cancelled at most once (the
cancellation is the guarded state change; cancelling a cancelled job changes nothing). A provider that is down leaves
the job for the next run (nothing is written for it).

S1-T2 (scheduled bookings): the rule above is for ASAP jobs only. A SCHEDULED job without a partner is cancelled the
same way (full refund) `INSTANT_SCHEDULED_NO_PARTNER_CANCEL_MINUTES` (60) before its start."""

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, and_, func, or_, select

from app.cancellations.service import cancel_job
from app.core.errors import ApiError
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent, JobEventType
from app.jobs.models import Job
from app.payments.models import RequesterType
from app.payments.provider import PaymentProvider

logger = logging.getLogger(__name__)
REASON = "no_partner_assigned"
UNASSIGNED = (JobStatus.READY_FOR_DISPATCH.value, JobStatus.OFFERED.value)
# S1-T2: scheduled jobs: also not yet validated / not yet released at the cut-off.
SCHEDULED_UNASSIGNED = (JobStatus.REQUESTED.value, JobStatus.VALIDATED.value, *UNASSIGNED)
NOT_SCHEDULED = or_(Job.booking_timing.is_(None), Job.booking_timing != "scheduled")
# G2 (handover 10I): the window counts from the LATEST dispatch start: the first entry to the queue (`dispatch_ready`)
# or a RE-dispatch after an assignment was released (`dispatch_reopened` from `assigned` / `accepted` / ...). An offer
# that merely expired or was rejected (`dispatch_reopened` from `offered`) is part of the same dispatch: no fresh window.
DISPATCH_STARTS = or_(
    JobEvent.event_type == JobEventType.DISPATCH_READY.value,
    and_(JobEvent.event_type == JobEventType.DISPATCH_REOPENED.value,
         func.coalesce(JobEvent.from_status, "") != JobStatus.OFFERED.value))


def due_query(now: datetime, minutes: int, limit: int = 100) -> Select[tuple[str]]:
    """The SQL of `due_job_ids`: unassigned ASAP jobs whose LATEST dispatch start is at least `minutes` old.

    G2: ONE row per job (the dispatch starts are grouped per job before the join), so several starts of one job can
    never use up `limit` and push other due jobs to a later run; a job with an active assignment (a worker on it) is
    never selected. Exposed so the tests can check the SQL itself, not only the de-duplicated list."""
    cutoff = now - timedelta(minutes=minutes)
    started = (select(JobEvent.job_id, func.max(JobEvent.created_at).label("at"))
               .where(DISPATCH_STARTS)
               .group_by(JobEvent.job_id).subquery())
    return (select(Job.id).join(started, started.c.job_id == Job.id)
            .where(Job.status.in_(UNASSIGNED), Job.assigned_worker_id.is_(None), started.c.at <= cutoff,
                   NOT_SCHEDULED)  # S1-T2: a scheduled job follows `scheduled_due_job_ids`
            .order_by(started.c.at, Job.id).limit(limit))


def due_job_ids(db: Any, now: datetime, minutes: int, limit: int = 100) -> list[str]:
    """Unassigned jobs whose dispatch started at least `minutes` ago (`due_query`; de-duplicated again as a backstop)."""
    rows = db.execute(due_query(now, minutes, limit))
    seen: dict[str, None] = {}
    for row in rows:
        seen.setdefault(row[0])
    return list(seen)


def scheduled_due_job_ids(db: Any, now: datetime, minutes_before: int, limit: int = 100) -> list[str]:
    """S1-T2 (contract section 12): a SCHEDULED job without a partner `minutes_before` (60) its start. Counted from the
    start, not from dispatch, so a re-dispatch (an assignment released) never extends it. Also a scheduled job still
    waiting for validation or for its release then: it can no longer be served in time."""
    rows = db.scalars(select(Job.id).where(
        Job.booking_timing == "scheduled", Job.status.in_(SCHEDULED_UNASSIGNED), Job.assigned_worker_id.is_(None),
        Job.scheduled_at <= now + timedelta(minutes=minutes_before)).order_by(Job.scheduled_at, Job.id).limit(limit))
    return list(dict.fromkeys(rows))


def run(database: Any, provider: PaymentProvider | None, *, minutes: int, now: datetime,
        limit: int = 100, scheduled_minutes_before: int | None = None) -> dict[str, list[str]]:
    """One pass. Returns the job ids `cancelled`, `skipped` (changed meanwhile) and `failed` (retried next run).
    `scheduled_minutes_before` (S1-T2, INSTANT_SCHEDULED_NO_PARTNER_CANCEL_MINUTES): also cancel unassigned scheduled
    jobs that close to their start; None = scheduled bookings are off (none exist)."""
    result: dict[str, list[str]] = {"cancelled": [], "skipped": [], "failed": []}
    with database.session_factory() as session:
        ids = due_job_ids(session, now, minutes, limit)
        if scheduled_minutes_before is not None:
            ids += [i for i in scheduled_due_job_ids(session, now, scheduled_minutes_before, limit) if i not in ids]
    for job_id in ids:
        with database.session_factory() as session:
            try:
                job = cancel_job(session, job_id, by=RequesterType.SYSTEM, by_id="system", reason=REASON, now=now,
                                 provider=provider)
                session.commit()
                result["cancelled" if job.status == JobStatus.CANCELLED.value else "skipped"].append(job_id)
            except ApiError as exc:
                session.rollback()
                kind = "skipped" if getattr(exc.details, "get", lambda *_: None)("reason") in (
                    "service_started", "finished") else "failed"
                result[kind].append(job_id)
                logger.warning("No-partner cancel of %s not done: %s", job_id, exc.message)
            except Exception:  # noqa: BLE001 - one job never stops the run
                session.rollback()
                result["failed"].append(job_id)
                logger.exception("No-partner cancel of %s failed", job_id)
    return result
