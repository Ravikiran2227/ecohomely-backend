"""Worker schedule writes (operations only) and evaluation (Module 34).

`is_scheduled_for` answers from the persisted schedule ONLY — never from
availability, capacity, eligibility, territory or dispatch. Nothing here
changes any of those. Dispatch (Module 36) calls it as one candidate
filter, at the job's service time (`scheduled_off`).

Timezone: schedule times are wall-clock times in the pilot operating
timezone, India Standard Time (UTC+05:30, no daylight saving). Instants
follow the backend convention (UTC; a naive datetime is UTC) and are
converted to IST once, here, to compare. Per-worker and multi-region
timezones are future scope.

Exceptions (Module 35): a date-specific override of the weekly schedule
(DAY_OFF / WORKING_OVERRIDE), managed by operations. `is_scheduled_for`
checks the date's active exception first and falls back to the weekly
schedule; an exception changes nothing else either. An exception date is
a calendar date in the same operating timezone.

Service windows (Module 37): `window_coverage` answers, for a job's
[start, end), whether the worker is scheduled at the start and whether
that date's working blocks (the same blocks `is_scheduled_for` uses)
cover the whole window continuously; adjacent blocks join. Blocks are
same-day only, so a window that ends on a later local date (including
exactly at midnight) is never covered — there are no overnight
semantics."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.schedule.models import (
    DayOfWeek,
    ScheduleExceptionType,
    WorkerScheduleEntry,
    WorkerScheduleException,
    WorkerScheduleExceptionBlock,
)
from app.workers.models import Worker

SCHEDULE_TIMEZONE = timezone(timedelta(hours=5, minutes=30), "IST")


@dataclass(frozen=True)
class ScheduleBlock:
    day_of_week: DayOfWeek
    start_time: time
    end_time: time
    active: bool = True

    @property
    def key(self) -> tuple[int, time, time]:
        return (self.day_of_week.value, self.start_time, self.end_time)


def schedule_for(db: Session, worker_id: str, day_of_week: DayOfWeek | None = None,
                 active_only: bool = False) -> list[WorkerScheduleEntry]:
    query = select(WorkerScheduleEntry).where(WorkerScheduleEntry.worker_id == worker_id)
    if day_of_week is not None:
        query = query.where(WorkerScheduleEntry.day_of_week == day_of_week.value)
    if active_only:
        query = query.where(WorkerScheduleEntry.active.is_(True))
    return list(db.scalars(query.order_by(WorkerScheduleEntry.day_of_week, WorkerScheduleEntry.start_time,
                                          WorkerScheduleEntry.end_time)))


def _validate(blocks: Sequence[ScheduleBlock]) -> None:
    """422 for an empty or reversed window, a repeated block, or two ACTIVE
    blocks overlapping on one day. Adjacent blocks (13:00 end, 13:00 start)
    do not overlap: a window includes its start and excludes its end."""
    seen: set[tuple[int, time, time]] = set()
    for block in blocks:
        if block.start_time >= block.end_time:
            raise ApiError(ErrorCode.VALIDATION, "start_time must be before end_time (no overnight blocks).",
                           details={"day_of_week": block.day_of_week.value})
        if block.key in seen:
            raise ApiError(ErrorCode.VALIDATION, "The same schedule block is listed twice.",
                           details={"day_of_week": block.day_of_week.value})
        seen.add(block.key)
    active = sorted((b for b in blocks if b.active), key=lambda b: b.key)
    for previous, current in zip(active, active[1:]):
        if previous.day_of_week == current.day_of_week and current.start_time < previous.end_time:
            raise ApiError(ErrorCode.VALIDATION, "Schedule blocks overlap on the same day.",
                           details={"day_of_week": current.day_of_week.value})


def replace_schedule(db: Session, worker: Worker, blocks: Sequence[ScheduleBlock],
                     now: datetime) -> list[WorkerScheduleEntry]:
    """The request is the worker's whole schedule (idempotent PUT): listed
    blocks are created or updated in place; every other row is deactivated,
    never deleted. An inactive worker can only be given inactive blocks
    (409 otherwise)."""
    _validate(blocks)
    if not worker.active and any(b.active for b in blocks):
        raise ApiError(ErrorCode.CONFLICT, "An inactive worker cannot be given an active schedule.")
    existing = {(r.day_of_week, r.start_time, r.end_time): r for r in schedule_for(db, worker.id)}
    for block in blocks:
        row = existing.pop(block.key, None)
        if row is None:
            db.add(WorkerScheduleEntry(id=f"sched-{uuid4().hex}", worker_id=worker.id,
                                       day_of_week=block.day_of_week.value, start_time=block.start_time,
                                       end_time=block.end_time, active=block.active, created_at=now,
                                       updated_at=now))
        elif row.active != block.active:
            row.active, row.updated_at = block.active, now
    for row in existing.values():  # left out of the request
        if row.active:
            row.active, row.updated_at = False, now
    db.flush()
    return schedule_for(db, worker.id)


def _local(at: datetime) -> datetime:
    aware = at if at.tzinfo else at.replace(tzinfo=UTC)
    return aware.astimezone(SCHEDULE_TIMEZONE)


def _working_blocks(db: Session, worker_id: str, on: date) -> list[tuple[time, time]]:
    """The worker's working blocks for local date `on`, by start time: the
    ACTIVE exception decides first — DAY_OFF: none; WORKING_OVERRIDE: its
    blocks — otherwise the ACTIVE weekly blocks of that weekday."""
    exception = active_exception(db, worker_id, on)
    if exception is not None:
        if exception.exception_type == ScheduleExceptionType.DAY_OFF.value:
            return []
        return [(b.start_time, b.end_time) for b in blocks_of(db, [exception.id])[exception.id]]
    return [(e.start_time, e.end_time)
            for e in schedule_for(db, worker_id, DayOfWeek(on.weekday()), active_only=True)]


def is_scheduled_for(db: Session, worker_id: str, at: datetime) -> bool:
    """Whether the worker is planned to work at `at`, from the persisted
    schedule only. The local (IST) date's ACTIVE exception decides first —
    DAY_OFF: no; WORKING_OVERRIDE: inside one of its blocks — otherwise an
    ACTIVE weekly block on that weekday. Windows include their start and
    exclude their end."""
    local = _local(at)
    moment = local.time().replace(tzinfo=None)
    return any(start <= moment < end for start, end in _working_blocks(db, worker_id, local.date()))


@dataclass(frozen=True)
class WindowCoverage:
    scheduled_at_start: bool
    # The whole [start, end) is inside the start date's blocks, without gaps.
    covers_window: bool


def window_coverage(db: Session, worker_id: str, start: datetime, end: datetime) -> WindowCoverage:
    """`is_scheduled_for(start)` plus continuous coverage of [start, end),
    from one read of the start date's blocks (Module 37). A window ending on
    a later local date is not covered (no overnight blocks exist)."""
    if end <= start:
        raise ValueError("A service window must end after it starts.")
    local_start, local_end = _local(start), _local(end)
    blocks = _working_blocks(db, worker_id, local_start.date())
    cursor = local_start.time().replace(tzinfo=None)
    if not any(s <= cursor < e for s, e in blocks):
        return WindowCoverage(scheduled_at_start=False, covers_window=False)
    if local_end.date() != local_start.date():
        return WindowCoverage(scheduled_at_start=True, covers_window=False)
    finish = local_end.time().replace(tzinfo=None)
    # Active blocks never overlap; a block starting where coverage ends
    # (adjacent) continues it.
    for s, e in sorted(blocks):
        if s <= cursor < e:
            cursor = e
    return WindowCoverage(scheduled_at_start=True, covers_window=cursor >= finish)


# --- Exceptions (Module 35) -----------------------------------------------------


def active_exception(db: Session, worker_id: str, on: date) -> WorkerScheduleException | None:
    return db.scalar(select(WorkerScheduleException).where(
        WorkerScheduleException.worker_id == worker_id, WorkerScheduleException.exception_date == on,
        WorkerScheduleException.active.is_(True)))


def blocks_of(db: Session, exception_ids: Sequence[str]) -> dict[str, list[WorkerScheduleExceptionBlock]]:
    blocks: dict[str, list[WorkerScheduleExceptionBlock]] = {i: [] for i in exception_ids}
    for block in db.scalars(select(WorkerScheduleExceptionBlock)
                            .where(WorkerScheduleExceptionBlock.exception_id.in_(exception_ids))
                            .order_by(WorkerScheduleExceptionBlock.start_time)):
        blocks[block.exception_id].append(block)
    return blocks


def exceptions_for(db: Session, worker_id: str, from_date: date | None = None, to_date: date | None = None,
                   include_inactive: bool = False) -> list[WorkerScheduleException]:
    """By date (inactive rows of a date before its active one, oldest first)."""
    if from_date is not None and to_date is not None and from_date > to_date:
        raise ApiError(ErrorCode.VALIDATION, "from_date must not be after to_date.")
    query = select(WorkerScheduleException).where(WorkerScheduleException.worker_id == worker_id)
    if from_date is not None:
        query = query.where(WorkerScheduleException.exception_date >= from_date)
    if to_date is not None:
        query = query.where(WorkerScheduleException.exception_date <= to_date)
    if not include_inactive:
        query = query.where(WorkerScheduleException.active.is_(True))
    return list(db.scalars(query.order_by(WorkerScheduleException.exception_date, WorkerScheduleException.active,
                                          WorkerScheduleException.created_at, WorkerScheduleException.id)))


def put_exception(db: Session, worker: Worker, on: date, exception_type: ScheduleExceptionType, reason: str | None,
                  blocks: Sequence[tuple[time, time]], now: datetime) -> WorkerScheduleException:
    """Creates or replaces the worker's exception for `on`. Everything is
    validated before any write (422; 409 for a WORKING_OVERRIDE on an
    inactive worker). An identical repeat changes nothing; otherwise the
    previous active exception is deactivated (kept) and the new one created,
    so a DAY_OFF and a WORKING_OVERRIDE never coexist for a date."""
    if exception_type == ScheduleExceptionType.DAY_OFF and blocks:
        raise ApiError(ErrorCode.VALIDATION, "A day_off exception has no working times.")
    if exception_type == ScheduleExceptionType.WORKING_OVERRIDE and not blocks:
        raise ApiError(ErrorCode.VALIDATION, "A working_override exception needs at least one block.")
    # The weekly rules, for blocks on that date's weekday.
    _validate([ScheduleBlock(DayOfWeek(on.weekday()), start, end) for start, end in blocks])
    if not worker.active and exception_type == ScheduleExceptionType.WORKING_OVERRIDE:
        raise ApiError(ErrorCode.CONFLICT, "An inactive worker cannot be given working hours.")

    current = active_exception(db, worker.id, on)
    wanted = sorted(blocks)
    if current is not None:
        same = (current.exception_type == exception_type.value and current.reason == reason
                and [(b.start_time, b.end_time) for b in blocks_of(db, [current.id])[current.id]] == wanted)
        if same:
            return current
        current.active, current.updated_at = False, now
        db.flush()  # free the date before the new active row
    created = WorkerScheduleException(id=f"schedx-{uuid4().hex}", worker_id=worker.id, exception_date=on,
                                      exception_type=exception_type.value, reason=reason, active=True,
                                      created_at=now, updated_at=now)
    db.add(created)
    db.flush()
    for start, end in wanted:
        db.add(WorkerScheduleExceptionBlock(id=f"schedxb-{uuid4().hex}", exception_id=created.id,
                                            start_time=start, end_time=end))
    db.flush()
    return created


def remove_exception(db: Session, worker_id: str, on: date, now: datetime) -> WorkerScheduleException:
    """Deactivates the date's active exception (404 if none); the weekly
    schedule applies again. Nothing else is touched."""
    current = active_exception(db, worker_id, on)
    if current is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No active schedule exception for this date.")
    current.active, current.updated_at = False, now
    db.flush()
    return current
