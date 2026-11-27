"""Module 45: commit-time worker capacity protection for explicit dispatch.

`DispatchService.offer_job` locks the selected worker's existing row
(`worker_lock`, `SELECT … FOR UPDATE` on PostgreSQL) and re-checks their
availability and derived workload (Module 26) before writing anything.
Losing a race is the existing 409 `exclusion_reasons`; nothing is written
and no other worker is tried.

What these SQLite tests prove: the commit-time re-check reads state
committed after candidate evaluation and refuses over-capacity offers,
under deterministic interleavings where a REAL competing dispatch
(`offer_job` in its own session/transaction) commits between the loser's
evaluation and its writes. What they cannot prove: PostgreSQL row-lock
blocking — SQLite has no row locks (the lock statement's PostgreSQL SQL is
checked by rendering it). See docs/dispatch_capacity_concurrency.md.

Workers w-a, w-b: Cleaning, eligible, available, Monday 09:00-17:00 IST.
Jobs: Cleaning, READY_FOR_DISPATCH, Monday 2030-01-07 10:00-12:00 IST.
Seeded workers are unscheduled, so dispatch excludes them."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql, sqlite

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.availability.service import workload_for
from app.core.clock import get_now
from app.core.errors import ApiError
from app.db.session import Database
from app.dispatch.service import DispatchService, worker_lock
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.schedule.service import SCHEDULE_TIMEZONE
from app.workers.models import Worker
from tests.conftest import bearer

OPS = bearer("dev-operations:ops-1")
OPS_ROOT = "/api/v1/dev/operations"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
MON = datetime(2030, 1, 7, tzinfo=SCHEDULE_TIMEZONE)
WA, WB = "w-a", "w-b"
VALID = timedelta(minutes=30)


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (WA, WB):
        _write(seeded_database, Worker(id=worker_id, workforce_type="employee", name=worker_id,
                                       phone=f"p-{worker_id}", service_category="Cleaning", active=True))
        _write(seeded_database, WorkerAvailability(worker_id=worker_id, status="available"),
               WorkerCapacity(worker_id=worker_id, max_capacity=1),
               WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                           status="active"),
               WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning",
                                   status="approved", approved_at=NOW))
        response = api.put(f"{OPS_ROOT}/workers/{worker_id}/schedule", headers=OPS,
                           json={"entries": [{"day_of_week": 0, "start_time": "09:00", "end_time": "17:00"}]})
        assert response.status_code == 200, response.text
    for job_id in ("job-a", "job-b", "job-c"):
        _job(seeded_database, job_id)


def _write(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _job(db: Database, job_id: str, status: str = "ready_for_dispatch", assigned: str | None = None) -> None:
    _write(db, Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
                   package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
                   scheduled_at=MON.replace(hour=10).astimezone(UTC), estimated_duration_minutes=120,
                   priority="normal", status=status))


def _capacity(db: Database, worker_id: str, maximum: int) -> None:
    _write(db, WorkerCapacity(worker_id=worker_id, max_capacity=maximum))


def _busy(db: Database, worker_id: str, n: int) -> None:
    """`n` accepted jobs assigned to the worker: existing workload."""
    for i in range(n):
        _job(db, f"busy-{worker_id}-{i}", status="accepted", assigned=worker_id)


def _dispatch(api: TestClient, job_id: str, worker_id: str | None = WA) -> Any:
    body: dict[str, Any] = {"valid_for_minutes": 30}
    if worker_id is not None:
        body["worker_id"] = worker_id
    return api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/offer", headers=OPS, json=body)


def _refused(response: Any, status: int = 409) -> dict[str, Any]:
    assert response.status_code == status, response.text
    return response.json()["error"]  # type: ignore[no-any-return]


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        def rows(model: Any, *cols: str) -> list[tuple[Any, ...]]:
            return sorted(tuple(getattr(r, c) for c in cols) for r in session.scalars(select(model)))

        return (rows(Job, "id", "status", "assigned_worker_id", "updated_at"),
                rows(JobOffer, "id", "job_id", "worker_id", "status"),
                rows(JobEvent, "id"),
                rows(Worker, "id", "active", "updated_at"),
                rows(WorkerAvailability, "worker_id", "status", "updated_at"),
                rows(WorkerCapacity, "worker_id", "max_capacity", "updated_at"))


def _offers(db: Database, worker_id: str | None = None) -> list[tuple[str, str, str]]:
    with db.session_factory() as session:
        query = select(JobOffer)
        if worker_id is not None:
            query = query.where(JobOffer.worker_id == worker_id)
        return sorted((o.job_id, o.worker_id, o.status) for o in session.scalars(query))


def _events(db: Database, job_id: str) -> list[str]:
    with db.session_factory() as session:
        return [e.event_type for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id))]


def _state(db: Database, job_id: str) -> tuple[str, str | None]:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job.status, job.assigned_worker_id


def _workload(db: Database, worker_id: str) -> int:
    with db.session_factory() as session:
        return workload_for(session, [worker_id], NOW)[worker_id]


def _competing_dispatch(db: Database, job_id: str, worker_id: str | None) -> Callable[[], None]:
    """A REAL dispatch in its own session and transaction, committed."""
    def run() -> None:
        with db.session_factory() as session:
            DispatchService(session, NOW).offer_job(job_id, valid_for=VALID, worker_id=worker_id,
                                                    requested_by="ops-2")
            session.commit()
    return run


def _between_evaluation_and_commit(monkeypatch: pytest.MonkeyPatch, *steps: Callable[[], None]) -> None:
    """Runs `steps` once, after the FIRST dispatch to rank its candidates and
    before it writes — the window Module 45 closes. Competing dispatches run
    unpatched (they rank normally)."""
    rank = DispatchService.rank_candidates
    fired: list[bool] = []

    def interleaved(self: DispatchService, candidates: Any) -> Any:
        ranked = rank(self, candidates)
        if not fired:
            fired.append(True)
            for step in steps:
                step()
        return ranked

    monkeypatch.setattr(DispatchService, "rank_candidates", interleaved)


def _lost_cleanly(api_response: Any, db: Database, job_id: str, reasons: list[str]) -> None:
    """The loser: stable 409, its job untouched, no offer, no event."""
    error = _refused(api_response)
    assert (error["code"], error["message"]) == ("conflict", "This worker cannot receive this job.")
    assert error["details"] == {"exclusion_reasons": reasons}
    assert _state(db, job_id) == ("ready_for_dispatch", None)
    assert not [o for o in _offers(db) if o[0] == job_id]  # seeded offers belong to other jobs
    assert _events(db, job_id) == []


# --- Sequential --------------------------------------------------------------------------------


def test_capacity_one_single_dispatch_succeeds(api: TestClient, seeded_database: Database) -> None:
    response = _dispatch(api, "job-a")
    assert response.status_code == 200, response.text
    assert _offers(seeded_database, WA) == [("job-a", WA, "pending")]
    assert _events(seeded_database, "job-a") == ["offered"]
    assert _workload(seeded_database, WA) == 1


def test_capacity_one_second_sequential_dispatch_is_refused(api: TestClient, seeded_database: Database) -> None:
    assert _dispatch(api, "job-a").status_code == 200
    before = _snapshot(seeded_database)
    # Evaluation already sees the pending offer as workload (Module 26).
    assert _refused(_dispatch(api, "job-b"))["details"]["exclusion_reasons"] == ["at_capacity"]
    assert _snapshot(seeded_database) == before
    # Auto-selection simply goes to the next worker with capacity.
    assert _dispatch(api, "job-b", worker_id=None).json()["candidate"]["worker_id"] == WB


def test_capacity_two_with_one_existing_workload(api: TestClient, seeded_database: Database) -> None:
    _capacity(seeded_database, WA, 2)
    _busy(seeded_database, WA, 1)
    assert _dispatch(api, "job-a").status_code == 200
    assert _workload(seeded_database, WA) == 2
    assert _refused(_dispatch(api, "job-b"))["details"]["exclusion_reasons"] == ["at_capacity"]


def test_capacity_two_already_full(api: TestClient, seeded_database: Database) -> None:
    _capacity(seeded_database, WA, 2)
    _busy(seeded_database, WA, 2)
    before = _snapshot(seeded_database)
    assert _refused(_dispatch(api, "job-a"))["details"]["exclusion_reasons"] == ["at_capacity"]
    assert _snapshot(seeded_database) == before


# --- Concurrent: same worker, different jobs -----------------------------------------------------


def test_capacity_one_job_a_job_b_race(api: TestClient, seeded_database: Database,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Both evaluate WA with workload 0 of 1; B commits first; A must not."""
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WA))
    _lost_cleanly(_dispatch(api, "job-a"), seeded_database, "job-a", ["at_capacity"])
    assert _offers(seeded_database, WA) == [("job-b", WA, "pending")]   # exactly one offer
    assert _state(seeded_database, "job-b") == ("offered", None)
    assert _events(seeded_database, "job-b") == ["offered"]              # exactly one event
    assert _workload(seeded_database, WA) == 1                           # never over capacity


def test_capacity_one_race_with_auto_selection_does_not_fall_back(
        api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """A auto-selects WA (ranked first); B takes WA's slot meanwhile. A is
    refused — it does NOT silently offer WB instead."""
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WA))
    _lost_cleanly(_dispatch(api, "job-a", worker_id=None), seeded_database, "job-a", ["at_capacity"])
    assert _offers(seeded_database, WB) == []
    # Operations dispatch again, explicitly: evaluation now ranks WB first.
    assert _dispatch(api, "job-a", worker_id=None).json()["candidate"]["worker_id"] == WB


def test_capacity_two_race_with_one_existing_workload(api: TestClient, seeded_database: Database,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    _capacity(seeded_database, WA, 2)
    _busy(seeded_database, WA, 1)
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WA))
    _lost_cleanly(_dispatch(api, "job-a"), seeded_database, "job-a", ["at_capacity"])
    assert _offers(seeded_database, WA) == [("job-b", WA, "pending")]   # one extra slot consumed
    assert _workload(seeded_database, WA) == 2


def test_capacity_two_job_a_b_c_race_exactly_two_succeed(api: TestClient, seeded_database: Database,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """A evaluates WA at 0 of 2; B and C both commit before A writes."""
    _capacity(seeded_database, WA, 2)
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WA),
                                   _competing_dispatch(seeded_database, "job-c", WA))
    _lost_cleanly(_dispatch(api, "job-a"), seeded_database, "job-a", ["at_capacity"])
    assert _offers(seeded_database, WA) == [("job-b", WA, "pending"), ("job-c", WA, "pending")]
    assert _workload(seeded_database, WA) == 2


def test_the_competing_dispatch_itself_is_checked_at_commit(seeded_database: Database,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Symmetric: a service-level dispatch that loses gets the ApiError (no
    IntegrityError) and its transaction can be rolled back cleanly."""
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WA))
    before_offers = None
    with seeded_database.session_factory() as session:
        with pytest.raises(ApiError) as refused:
            DispatchService(session, NOW).offer_job("job-a", valid_for=VALID, worker_id=WA)
        assert (refused.value.status_code, refused.value.details) == (409, {"exclusion_reasons": ["at_capacity"]})
        session.rollback()
        before_offers = _offers(seeded_database, WA)
    assert before_offers == [("job-b", WA, "pending")]
    assert _state(seeded_database, "job-a") == ("ready_for_dispatch", None)


# --- Concurrent: other changes between evaluation and commit -----------------------------------------


def test_worker_becomes_unavailable_before_commit(api: TestClient, seeded_database: Database,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    _between_evaluation_and_commit(
        monkeypatch, lambda: _write(seeded_database, WorkerAvailability(worker_id=WA, status="unavailable")))
    _lost_cleanly(_dispatch(api, "job-a"), seeded_database, "job-a", ["unavailable"])


def test_worker_capacity_lowered_before_commit(api: TestClient, seeded_database: Database,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    _capacity(seeded_database, WA, 2)
    _busy(seeded_database, WA, 1)
    _between_evaluation_and_commit(monkeypatch, lambda: _capacity(seeded_database, WA, 1))
    _lost_cleanly(_dispatch(api, "job-a"), seeded_database, "job-a", ["at_capacity"])


def test_worker_accepts_other_work_before_commit(api: TestClient, seeded_database: Database,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """Any committed workload counts: here an assigned open job."""
    _between_evaluation_and_commit(monkeypatch, lambda: _busy(seeded_database, WA, 1))
    _lost_cleanly(_dispatch(api, "job-a"), seeded_database, "job-a", ["at_capacity"])


@pytest.mark.parametrize("label, change", [
    ("job no longer dispatchable", lambda db: _job(db, "job-a", status="validated")),
    ("job assigned", lambda db: _job(db, "job-a", assigned=WB)),
    ("pending offer appeared", lambda db: _write(db, JobOffer(
        id="stray", job_id="job-a", worker_id=WB, offered_at=NOW, expires_at=NOW + VALID, status="pending",
        priority="normal"))),
])
def test_module_44_job_guards_still_apply(api: TestClient, seeded_database: Database,
                                          monkeypatch: pytest.MonkeyPatch, label: str,
                                          change: Callable[[Database], None]) -> None:
    _between_evaluation_and_commit(monkeypatch, lambda: change(seeded_database))
    error = _refused(_dispatch(api, "job-a"))
    assert error["message"] == "This job is not available for dispatch."
    assert _events(seeded_database, "job-a") == []
    assert not [o for o in _offers(seeded_database, WA)]


def test_lowered_capacity_does_not_revoke_existing_work(api: TestClient, seeded_database: Database) -> None:
    """Module 26 unchanged: capacity is checked when offering, never retroactively."""
    _capacity(seeded_database, WA, 2)
    assert _dispatch(api, "job-a").status_code == 200
    assert _dispatch(api, "job-b").status_code == 200
    _capacity(seeded_database, WA, 1)
    assert [o[2] for o in _offers(seeded_database, WA)] == ["pending", "pending"]
    assert _refused(_dispatch(api, "job-c"))["details"]["exclusion_reasons"] == ["at_capacity"]


# --- Different workers stay independent ---------------------------------------------------------------


def test_different_workers_do_not_block_each_other(api: TestClient, seeded_database: Database,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WB))
    response = _dispatch(api, "job-a")
    assert response.status_code == 200, response.text
    assert _offers(seeded_database, WA) + _offers(seeded_database, WB) == [("job-a", WA, "pending"),
                                                                         ("job-b", WB, "pending")]
    assert (_events(seeded_database, "job-a"), _events(seeded_database, "job-b")) == (["offered"], ["offered"])


def _statements(db: Database) -> tuple[list[tuple[str, Any]], Callable[[], None]]:
    seen: list[tuple[str, Any]] = []

    def record(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool) -> None:
        seen.append((statement, parameters))

    event.listen(db.engine, "before_cursor_execute", record)
    return seen, lambda: event.remove(db.engine, "before_cursor_execute", record)


def test_the_lock_is_scoped_to_the_selected_worker(api: TestClient, seeded_database: Database) -> None:
    """Exactly one lock statement per dispatch, for the selected worker's row
    only — no table, job or global lock."""
    lock_sql = str(worker_lock(WA).compile(dialect=sqlite.dialect()))
    seen, stop = _statements(seeded_database)
    try:
        assert _dispatch(api, "job-a", worker_id=None).status_code == 200
    finally:
        stop()
    locks = [params for sql, params in seen if sql == lock_sql]
    assert locks == [(WA,)]


def test_the_lock_renders_as_a_postgresql_row_lock() -> None:
    """The PostgreSQL statement (what production runs): a single-row
    `FOR UPDATE` on `workers` by primary key. SQLite omits the clause."""
    pg = " ".join(str(worker_lock(WA).compile(dialect=postgresql.dialect())).split())
    assert pg == "SELECT workers.id FROM workers WHERE workers.id = %(id_1)s FOR UPDATE"
    assert "FOR UPDATE" not in str(worker_lock(WA).compile(dialect=sqlite.dialect()))


def test_lock_precedes_every_write(api: TestClient, seeded_database: Database) -> None:
    """Lock order: worker row first, then the job update, then the offer
    insert (the only rows dispatch writes)."""
    lock_sql = str(worker_lock(WA).compile(dialect=sqlite.dialect()))
    seen, stop = _statements(seeded_database)
    try:
        assert _dispatch(api, "job-a").status_code == 200
    finally:
        stop()
    order = [sql.split()[0] if sql != lock_sql else "LOCK" for sql, _ in seen
             if sql == lock_sql or sql.split()[0] in ("UPDATE", "INSERT")]
    assert order == ["LOCK", "UPDATE", "INSERT", "INSERT"]  # lock, job CAS, job event, offer


def test_a_refused_check_writes_nothing_and_no_integrity_error(api: TestClient, seeded_database: Database,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    _between_evaluation_and_commit(monkeypatch, _competing_dispatch(seeded_database, "job-b", WA))
    before_workers = _snapshot(seeded_database)[3:]
    response = _dispatch(api, "job-a")
    assert response.status_code == 409 and "IntegrityError" not in response.text
    assert _snapshot(seeded_database)[3:] == before_workers  # worker/availability/capacity rows unchanged


# --- Hardening: availability / capacity writes take the same worker-row lock ----------------------


def _locked_then_written(seen: list[tuple[str, Any]], worker_id: str, table: str) -> list[str]:
    lock_sql = str(worker_lock(worker_id).compile(dialect=sqlite.dialect()))
    return ["LOCK" if (sql, params) == (lock_sql, (worker_id,)) else sql.split()[0] for sql, params in seen
            if (sql == lock_sql) or (sql.split()[0] in ("UPDATE", "INSERT") and table in sql)]


def test_capacity_update_takes_the_worker_lock_before_writing(api: TestClient, seeded_database: Database) -> None:
    seen, stop = _statements(seeded_database)
    try:
        response = api.put(f"{OPS_ROOT}/workers/{WA}/capacity", headers=OPS, json={"max_capacity": 2})
    finally:
        stop()
    assert response.status_code == 200, response.text
    assert _locked_then_written(seen, WA, "worker_capacity") == ["LOCK", "UPDATE"]


def test_availability_update_takes_the_worker_lock_before_writing(api: TestClient,
                                                                  seeded_database: Database) -> None:
    seen, stop = _statements(seeded_database)
    try:
        response = api.put("/api/v1/worker/availability", headers=bearer(f"dev:{WA}:employee"),
                           json={"status": "on_break"})
    finally:
        stop()
    assert response.status_code == 200, response.text
    assert _locked_then_written(seen, WA, "worker_availability") == ["LOCK", "UPDATE"]


def test_first_availability_write_is_locked_too(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.execute(WorkerAvailability.__table__.delete().where(WorkerAvailability.worker_id == WA))
    seen, stop = _statements(seeded_database)
    try:
        response = api.put("/api/v1/worker/availability", headers=bearer(f"dev:{WA}:employee"),
                           json={"status": "available"})
    finally:
        stop()
    assert response.status_code == 200, response.text
    assert _locked_then_written(seen, WA, "worker_availability") == ["LOCK", "INSERT"]


def test_updates_lock_only_their_own_worker(api: TestClient, seeded_database: Database) -> None:
    seen, stop = _statements(seeded_database)
    try:
        api.put(f"{OPS_ROOT}/workers/{WB}/capacity", headers=OPS, json={"max_capacity": 3})
    finally:
        stop()
    lock_prefix = str(worker_lock(WA).compile(dialect=sqlite.dialect()))
    assert [params for sql, params in seen if sql == lock_prefix] == [(WB,)]


def test_capacity_raised_before_commit_is_honoured(api: TestClient, seeded_database: Database,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    _busy(seeded_database, WA, 1)
    _capacity(seeded_database, WA, 2)  # evaluation sees 1 of 2
    _between_evaluation_and_commit(monkeypatch, lambda: _capacity(seeded_database, WA, 3))
    assert _dispatch(api, "job-a").status_code == 200
    assert _workload(seeded_database, WA) == 2


def test_availability_restored_before_commit_is_honoured(api: TestClient, seeded_database: Database,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    _between_evaluation_and_commit(
        monkeypatch, lambda: _write(seeded_database, WorkerAvailability(worker_id=WA, status="available",
                                                                        reason="back")))
    assert _dispatch(api, "job-a").status_code == 200
