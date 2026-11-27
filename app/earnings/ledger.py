"""T2-M4: E-110 ledger credit on `job.completed`, and the IST payout week.

Session T owns `app/jobs`, so the credit is written by a mapper `after_insert` listener on `JobEvent` (registered when
this module is imported, from `app/db/models.py`): when a job event with `to_status = completed` is inserted, the
completed job's assigned worker gets one `job_fee` entry in the SAME flush / transaction (a rolled-back completion
leaves no credit; a failed credit fails the completion). Unique (`job_id`, `kind`): a second credit is refused.

Not credited: a job without an assigned worker, and a follow-up re-clean (`re_clean_of_job_id` set; OPEN-T2-9).

Completed jobs that exist without an entry (seeded data, jobs completed before migration 0036) are credited by
`credit_completed_jobs` (`python -m app.payouts.ops credit-completed`), idempotent.

Payout week: ISO week in IST (Monday 00:00 to Sunday 23:59 IST), written `YYYY-Www`. An entry belongs to the week of
its completion, or to the next open week when that week is already closed (a late completion is never lost).

H1 (REVIEW_S1): the credit and the week close are serialised by ONE PostgreSQL transaction-level advisory lock, the
ledger lock (`lock_ledger`). A credit takes it SHARED (credits never wait for each other), the week close takes it
EXCLUSIVE, so the close waits until every credit in flight has committed, and a credit that starts during a close waits
until the close has committed and then sees the closed week. Lock order (one order, everywhere): the ledger lock FIRST,
then the payout rows (`payout_week_closures`, `payout_lines`, `payout_batches`). The close never locks job rows, so the
completion's own job locks (taken before the credit) cannot form a cycle with it. SQLite (development only) serialises
writers by itself. An entry that still lands in a closed week (data written outside this path) is picked up by the next
close (`app.payouts.service.close_week`, `payout_line_entries`)."""

import re
import zlib
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import event, insert, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.earnings.fee_table import CURRENCY, FEE_TABLE_VERSION, fee_for
from app.earnings.models import EarningEntry
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.payouts.models import PayoutWeekClosure

IST = timezone(timedelta(hours=5, minutes=30), "IST")
WEEK_PATTERN = re.compile(r"^(\d{4})-W(\d{2})$")
JOB_FEE = "job_fee"
MODEL = "instant"  # every job in 05 is an Instant job (Regular bookings live in Firestore, never here)

_jobs = Job.__table__
_entries = EarningEntry.__table__
_closures = PayoutWeekClosure.__table__


def utc(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)


def week_of(at: datetime) -> str:
    year, week, _ = utc(at).astimezone(IST).isocalendar()
    return f"{year}-W{week:02d}"


def parse_week(value: str) -> str:
    """The canonical week string; ValueError for anything else (e.g. `2026-W54`)."""
    match = WEEK_PATTERN.match(value or "")
    if not match:
        raise ValueError("week must look like 2026-W47")
    date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)  # raises for a week the year does not have
    return value


def week_start(week: str) -> datetime:
    match = WEEK_PATTERN.match(parse_week(week))
    assert match is not None
    monday = date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
    return datetime.combine(monday, time(0, 0), IST).astimezone(UTC)


def close_time(week: str) -> datetime:
    """Sunday 23:59 IST of the week (contract E-113)."""
    return week_start(week) + timedelta(days=7, minutes=-1)


def next_week(week: str) -> str:
    return week_of(week_start(week) + timedelta(days=7))


def previous_week(week: str) -> str:
    return week_of(week_start(week) - timedelta(days=1))


LEDGER_LOCK_KEY = zlib.crc32(b"ecohomely.payout_ledger")  # a fixed 32-bit advisory-lock key (H1)


def lock_ledger(connection: Connection, *, exclusive: bool) -> None:
    """H1: take the ledger lock for the rest of the transaction (released at commit or rollback). PostgreSQL only."""
    if connection.dialect.name != "postgresql":
        return
    function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    connection.execute(text(f"SELECT {function}(:key)"), {"key": LEDGER_LOCK_KEY})


def _open_week(connection: Connection, week: str) -> str:
    closed = set(connection.execute(select(_closures.c.week).where(_closures.c.week >= week)).scalars())
    while week in closed:
        week = next_week(week)
    return week


def credit_job(connection: Connection, job_id: str, *, earned_at: datetime, now: datetime) -> bool:
    """Writes the job's `job_fee` entry; False (nothing written) when there is nothing to credit."""
    job = connection.execute(select(_jobs.c.assigned_worker_id, _jobs.c.service_category, _jobs.c.package_id,
                                    _jobs.c.re_clean_of_job_id).where(_jobs.c.id == job_id)).one_or_none()
    if job is None or job.assigned_worker_id is None or job.re_clean_of_job_id is not None:
        return False
    lock_ledger(connection, exclusive=False)  # H1: before reading the closed weeks (one lock order)
    if connection.execute(select(_entries.c.id).where(_entries.c.job_id == job_id,
                                                      _entries.c.kind == JOB_FEE)).first() is not None:
        return False
    fee = fee_for(MODEL)
    if fee is None:
        raise RuntimeError(f"The fee table {FEE_TABLE_VERSION} has no entry for {MODEL} jobs.")
    connection.execute(insert(_entries).values(
        worker_id=job.assigned_worker_id, job_id=job_id, kind=JOB_FEE, fee_minor=fee.fee_minor, currency=CURRENCY,
        fee_table_version=FEE_TABLE_VERSION, fee_status=fee.status, model=MODEL,
        service_category=job.service_category, package_id=job.package_id,
        week=_open_week(connection, week_of(earned_at)), earned_at=utc(earned_at), created_at=utc(now)))
    return True


def _on_job_event(_mapper: Any, connection: Connection, target: JobEvent) -> None:
    if target.to_status != JobStatus.COMPLETED.value:
        return
    at = target.created_at or datetime.now(UTC)
    credit_job(connection, target.job_id, earned_at=at, now=at)


def credit_completed_jobs(db: Session, *, now: datetime) -> int:
    """Credits every completed job that has no `job_fee` entry yet (seeded jobs, jobs from before 0036)."""
    credited = 0
    missing = db.scalars(select(Job.id).where(Job.status == JobStatus.COMPLETED.value, ~Job.id.in_(
        select(EarningEntry.job_id).where(EarningEntry.kind == JOB_FEE))).order_by(Job.id)).all()
    connection = db.connection()
    for job_id in missing:
        completed_at = db.scalar(select(JobEvent.created_at).where(
            JobEvent.job_id == job_id, JobEvent.to_status == JobStatus.COMPLETED.value).order_by(
            JobEvent.created_at.desc(), JobEvent.id.desc()).limit(1))
        if completed_at is None:
            completed_at = db.scalar(select(Job.updated_at).where(Job.id == job_id)) or now
        credited += credit_job(connection, job_id, earned_at=completed_at, now=now)
    return credited


if not event.contains(JobEvent, "after_insert", _on_job_event):
    event.listen(JobEvent, "after_insert", _on_job_event)
