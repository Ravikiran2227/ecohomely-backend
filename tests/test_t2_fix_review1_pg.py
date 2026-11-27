"""REVIEW_S1 H1 on real PostgreSQL: the week close and an earning credit are serialised by the ledger lock (one lock
order), and an entry that still lands in a closed week is picked up by the next close.

Each test runs in its own throw-away schema of T2's disposable database (`ECOHOMELY_TEST_POSTGRES_URL`), created and
dropped here; nothing else in that database is touched. Two sessions on two threads; "blocked" means the second
transaction had not finished 1.5 seconds after it started while the first still held the lock."""

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.dev.seed import seed
from app.earnings import ledger
from app.earnings.models import EarningEntry
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM, JobEventType, record_job_event
from app.jobs.models import Job
from app.payouts import service
from app.payouts.models import PayoutLine, PayoutLineEntry
from tests.disposable_db import disposable_postgres_url

PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
W02, W03 = "2030-W02", "2030-W03"
TUESDAY = datetime(2030, 1, 8, 5, 0, tzinfo=UTC)  # in W02
AFTER_CLOSE = datetime(2030, 1, 13, 18, 30, tzinfo=UTC)  # Monday 14 Jan 2030 00:00 IST: W02 has ended
FEE = 25_000
WAIT = 1.5


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    schema = f"t2_h1_{uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    separator = "&" if "?" in PG_URL else "?"
    db = Database(f"{PG_URL}{separator}options={quote(f'-csearch_path={schema}')}")
    try:
        Base.metadata.create_all(db.engine)
        with db.session_factory() as session, session.begin():
            seed(session, now=TUESDAY - timedelta(days=1))
        yield db
    finally:
        db.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))  # only the schema created above
        admin.dispose()


def complete_in(session: Session, job_id: str, worker_id: str, at: datetime) -> None:
    """The completion as the real transition writes it; the credit runs in the same flush (and takes the lock)."""
    job = session.get(Job, job_id)
    assert job is not None
    job.assigned_worker_id, job.status = worker_id, JobStatus.COMPLETED.value
    session.flush()
    record_job_event(session, job_id=job_id, event_type=JobEventType.QUALITY_PASSED, actor=SYSTEM, now=at,
                     from_status=JobStatus.QUALITY_REVIEW, to_status=JobStatus.COMPLETED)
    session.flush()


def in_thread(db: Database, work: Callable[[Session], Any]) -> tuple[threading.Thread, threading.Event, dict[str, Any]]:
    done, result = threading.Event(), {}

    def run() -> None:
        try:
            with db.session_factory() as session, session.begin():
                result["value"] = work(session)
        except BaseException as exc:  # noqa: BLE001 - checked by the test
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, done, result


def close_w02(session: Session) -> dict[str, Any]:
    return service.close_week(session, week=W02, now=AFTER_CLOSE, minimum_minor=1, closed_by="system:test")


def entry_weeks(db: Database) -> dict[str, str]:
    with db.session_factory() as session:
        return dict(session.execute(select(EarningEntry.job_id, EarningEntry.week)).tuples().all())


def test_a_close_waits_for_a_credit_in_flight_and_counts_it(pg: Database) -> None:
    with pg.session_factory() as credit:
        complete_in(credit, "job-1001", "w-1001", TUESDAY)  # credited, NOT committed: holds the lock shared
        thread, done, result = in_thread(pg, close_w02)
        blocked = not done.wait(WAIT)
        credit.commit()
    thread.join(30)
    assert blocked, "the close did not wait for the credit in flight"
    assert "error" not in result, result
    assert (result["value"]["payable"], result["value"]["payable_minor"]) == (1, FEE)
    with pg.session_factory() as session:
        line = session.scalar(select(PayoutLine).where(PayoutLine.week == W02, PayoutLine.worker_id == "w-1001"))
        assert line is not None and line.earned_minor == FEE
        assert session.scalars(select(PayoutLineEntry.line_id)).all() == [line.id]


def test_a_credit_waits_for_a_close_in_flight_and_goes_to_the_next_open_week(pg: Database) -> None:
    with pg.session_factory() as closing:
        close_w02(closing)  # W02 closed, NOT committed: holds the lock exclusive
        thread, done, result = in_thread(pg, lambda s: complete_in(s, "job-1003", "w-1001", TUESDAY))
        blocked = not done.wait(WAIT)
        closing.commit()
    thread.join(30)
    assert blocked, "the credit did not wait for the close in flight"
    assert "error" not in result, result
    assert entry_weeks(pg) == {"job-1003": W03}  # completed in W02, which had closed: the next open week


def test_without_the_lock_the_race_loses_the_entry_and_the_next_close_picks_it_up(
        pg: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control (the mutation): with the ledger lock switched off, the review's race is real: the close finishes while
    the credit is still in flight, and the entry lands in the closed week without a line. The H1 pick-up then pays it
    with the next close, once."""
    monkeypatch.setattr(ledger, "lock_ledger", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "lock_ledger", lambda *_a, **_k: None)
    with pg.session_factory() as credit:
        complete_in(credit, "job-1001", "w-1001", TUESDAY)
        thread, done, result = in_thread(pg, close_w02)
        finished_early = done.wait(WAIT)
        credit.commit()
    thread.join(30)
    assert finished_early and result["value"]["payable_minor"] == 0  # the lost update the review describes
    assert entry_weeks(pg) == {"job-1001": W02}
    monkeypatch.undo()
    with pg.session_factory() as session, session.begin():
        summary = service.close_week(session, week=W03, now=AFTER_CLOSE + timedelta(days=7), minimum_minor=1,
                                     closed_by="system:test")
    assert (summary["late_entries"], summary["late_minor"], summary["payable_minor"]) == (1, FEE, FEE)
    with pg.session_factory() as session:
        links = session.scalars(select(PayoutLineEntry)).all()
        assert [(l.late,) for l in links] == [(True,)]


def test_h9_the_trial_reminder_match_runs_in_postgresql(pg: Database) -> None:
    """REVIEW_S1 H9 on PostgreSQL: the JSON-field match compiles to `->>` and finds only the same trial end."""
    from app.gates.models import WorkerSubscription
    from app.notifications import journey
    from app.notifications.models import NotificationCategory

    ends = TUESDAY + timedelta(hours=10)
    with pg.session_factory() as session, session.begin():
        session.add(WorkerSubscription(id="sub-h9", auth_subject="fb-h9", worker_id="w-1001", plan="solo",
                                       status="trial", trial_started_at=ends - timedelta(days=7), trial_ends_at=ends,
                                       created_at=TUESDAY, updated_at=TUESDAY))
    with pg.session_factory() as session, session.begin():
        assert journey.trial_reminders(session, now=TUESDAY, notice_hours=24) == [
            {"recipient": "w-1001", "category": "trial_ending"}]
    with pg.session_factory() as session, session.begin():
        assert journey.trial_reminders(session, now=TUESDAY + timedelta(hours=1), notice_hours=24) == []
        stamp = ends.astimezone(UTC).isoformat()
        assert journey._sent(session, "w-1001", NotificationCategory.TRIAL_ENDING, stamp)
        assert not journey._sent(session, "w-1001", NotificationCategory.TRIAL_ENDING, TUESDAY.isoformat())


def test_one_lock_order_the_ledger_lock_comes_first(pg: Database) -> None:
    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(pg.engine, "before_cursor_execute", capture)
    try:
        with pg.session_factory() as session, session.begin():
            complete_in(session, "job-1001", "w-1001", TUESDAY)
        credit = list(statements)
        statements.clear()
        with pg.session_factory() as session, session.begin():
            close_w02(session)
        closing = list(statements)
    finally:
        event.remove(pg.engine, "before_cursor_execute", capture)

    def first(found: list[str], needle: str) -> int:
        return next(i for i, s in enumerate(found) if needle in s)

    assert first(credit, "pg_advisory_xact_lock_shared") < first(credit, "FROM payout_week_closures")
    assert first(credit, "pg_advisory_xact_lock_shared") < first(credit, "INSERT INTO earning_entries")
    lock = first(closing, "pg_advisory_xact_lock(")
    assert lock < first(closing, "payout_week_closures") and lock < first(closing, "payout_lines")
    assert not [s for s in closing if "FROM jobs" in s and "FOR UPDATE" in s]  # the close never locks job rows
