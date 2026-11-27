"""Module 45 hardening: REAL PostgreSQL concurrency for the worker-row lock.

Runs only when `ECOHOMELY_TEST_POSTGRES_URL` points at a disposable
PostgreSQL database (the schema is dropped and recreated per test), e.g.

    ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e

Each test sends real concurrent HTTP requests (threads, one app, one
PostgreSQL connection pool). A "holder" request is paused INSIDE its
transaction, after its locked write and before its commit; the "waiter"
request is then started, and the test observes it blocked in PostgreSQL
(`pg_stat_activity.wait_event_type = 'Lock'` on the worker `FOR UPDATE`, or
on the job row) before releasing the holder. Nothing here is simulated."""

import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier, Event
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.availability import router as availability_router
from app.availability.models import WorkerAvailability, WorkerCapacity
from app.availability.service import workload_for
from app.core.clock import get_now
from app.db.base import Base
from app.db.session import Database
from app.dispatch.service import DispatchService
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.offers.models import JobOffer
from app.schedule.service import SCHEDULE_TIMEZONE
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.disposable_db import disposable_postgres_url

# Set only to a provably disposable database (`tests/disposable_db.py`).
PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")

OPS = bearer("dev-operations:ops-1")
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
MON = datetime(2030, 1, 7, tzinfo=SCHEDULE_TIMEZONE)
WA, WB = "w-a", "w-b"
JOBS = [f"job-{i}" for i in range(10)]
WAIT = 20.0


# --- Fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    database = Database(PG_URL)
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        for worker_id in (WA, WB):
            session.add(Worker(id=worker_id, workforce_type="employee", name=worker_id, phone=f"p-{worker_id}",
                               service_category="Cleaning", active=True))
        session.flush()
        for worker_id in (WA, WB):
            session.add_all([
                WorkerAvailability(worker_id=worker_id, status="available"),
                WorkerCapacity(worker_id=worker_id, max_capacity=1),
                WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id="cleaning", level="basic",
                            status="active"),
                WorkerQualification(id=f"q-{worker_id}", worker_id=worker_id, service_id="cleaning",
                                    status="approved", approved_at=NOW)])
        for job_id in JOBS:
            session.add(_job(job_id))
    yield database
    Base.metadata.drop_all(database.engine)
    database.dispose()


@pytest.fixture
def api(pg: Database) -> Iterator[TestClient]:
    app = create_app(make_settings(), database=pg, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        for worker_id in (WA, WB):
            response = client.put(f"/api/v1/dev/operations/workers/{worker_id}/schedule", headers=OPS, json={
                "entries": [{"day_of_week": 0, "start_time": "09:00", "end_time": "17:00"}]})
            assert response.status_code == 200, response.text
        yield client


def _job(job_id: str, status: str = "ready_for_dispatch", assigned: str | None = None) -> Job:
    return Job(id=job_id, assigned_worker_id=assigned, customer_name="C", service_category="Cleaning",
               package_name="P", address="A", area="B", latitude=0.0, longitude=0.0,
               scheduled_at=MON.replace(hour=10).astimezone(UTC), estimated_duration_minutes=120,
               priority="normal", status=status)


def _set(pg: Database, *rows: Any) -> None:
    with pg.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


# --- Requests ---------------------------------------------------------------------------------


def _dispatch(api: TestClient, job_id: str, worker_id: str = WA) -> Callable[[], Any]:
    return lambda: api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                            json={"valid_for_minutes": 30, "worker_id": worker_id})


def _capacity(api: TestClient, maximum: int, worker_id: str = WA) -> Callable[[], Any]:
    return lambda: api.put(f"/api/v1/dev/operations/workers/{worker_id}/capacity", headers=OPS,
                           json={"max_capacity": maximum})


def _availability(api: TestClient, status: str, worker_id: str = WA) -> Callable[[], Any]:
    return lambda: api.put("/api/v1/worker/availability", headers=bearer(f"dev:{worker_id}:employee"),
                           json={"status": status, "reason": "test"})


class _Hold:
    """Pauses the FIRST call of a wrapped function after it returns — i.e.
    inside the request transaction, with its locks held, before commit."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        self.holding, self.release = Event(), Event()
        original, used = getattr(owner, name), []

        def held(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            if not used:
                used.append(True)
                self.holding.set()
                assert self.release.wait(WAIT), "holder was never released"
            return result

        monkeypatch.setattr(owner, name, held)


def _hold_dispatch(mp: pytest.MonkeyPatch) -> _Hold:
    return _Hold(mp, DispatchService, "offer_job")


def _hold_capacity(mp: pytest.MonkeyPatch) -> _Hold:
    return _Hold(mp, availability_router, "set_max_capacity")


def _hold_availability(mp: pytest.MonkeyPatch) -> _Hold:
    return _Hold(mp, availability_router, "set_availability")


def _lock_waiters(pg: Database, like: str) -> int:
    with pg.engine.connect() as connection:
        return connection.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock' AND query ILIKE :like"),
            {"like": like}).scalar_one()


def _await_lock_waiter(pg: Database, like: str) -> None:
    deadline = time.monotonic() + WAIT
    while _lock_waiters(pg, like) < 1:
        assert time.monotonic() < deadline, f"no request ever waited on a lock ({like})"
        time.sleep(0.05)


WORKER_LOCK = "%FROM workers%FOR UPDATE%"  # the worker-row lock statement (multi-line SQL)
JOB_UPDATE = "UPDATE jobs SET%"


def _serialized(pg: Database, hold: _Hold, first: Callable[[], Any], second: Callable[[], Any],
                waits_on: str = WORKER_LOCK) -> tuple[Any, Any]:
    """`first` runs and pauses holding its lock; `second` starts and is seen
    BLOCKED in PostgreSQL; then `first` commits and `second` proceeds."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        holder = pool.submit(first)
        assert hold.holding.wait(WAIT), "holder never reached its locked write"
        waiter = pool.submit(second)
        _await_lock_waiter(pg, waits_on)
        assert not waiter.done()                 # really blocked, not just slow
        hold.release.set()
        return holder.result(WAIT), waiter.result(WAIT)


def _ok(response: Any) -> None:
    assert response.status_code == 200, response.text


def _conflict(response: Any, reasons: list[str] | None = None) -> dict[str, Any]:
    assert response.status_code == 409, response.text
    assert "IntegrityError" not in response.text
    error: dict[str, Any] = response.json()["error"]
    if reasons is not None:
        assert error["details"] == {"exclusion_reasons": reasons}
    return error


def _state(pg: Database) -> dict[str, Any]:
    with pg.session_factory() as session:
        return {
            "offers": sorted((o.job_id, o.worker_id, o.status) for o in session.scalars(select(JobOffer))),
            "jobs": {j.id: (j.status, j.assigned_worker_id) for j in session.scalars(select(Job))},
            "events": sorted((e.job_id, e.event_type) for e in session.scalars(select(JobEvent))),
            "workload": workload_for(session, [WA, WB], NOW),
            "capacity": {c.worker_id: c.max_capacity for c in session.scalars(select(WorkerCapacity))},
            "availability": {a.worker_id: a.status for a in session.scalars(select(WorkerAvailability))},
        }


# --- A. dispatch vs dispatch, same worker ---------------------------------------------------------


def test_dispatch_vs_dispatch_same_worker(pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The required scenario: capacity 1, workload 0, Job A and Job B to W.
    B evaluates W as free, then waits on W's row lock; after A commits, B
    re-reads W's workload and gets the existing 409."""
    hold = _hold_dispatch(monkeypatch)
    first, second = _serialized(pg, hold, _dispatch(api, "job-0"), _dispatch(api, "job-1"))
    _ok(first)
    _conflict(second, ["at_capacity"])
    state = _state(pg)
    assert state["offers"] == [("job-0", WA, "pending")]
    assert (state["jobs"]["job-0"], state["jobs"]["job-1"]) == (("offered", None), ("ready_for_dispatch", None))
    assert state["events"] == [("job-0", "offered")]
    assert state["workload"][WA] == 1


@pytest.mark.parametrize("capacity", [1, 3])
def test_dispatch_burst_never_exceeds_capacity(pg: Database, api: TestClient, capacity: int) -> None:
    """Ten truly simultaneous dispatches of ten jobs to W, released together."""
    _set(pg, WorkerCapacity(worker_id=WA, max_capacity=capacity))
    start = Barrier(len(JOBS))

    def go(job_id: str) -> Any:
        start.wait(WAIT)
        return _dispatch(api, job_id)()

    with ThreadPoolExecutor(max_workers=len(JOBS)) as pool:
        responses = list(pool.map(go, JOBS))
    assert sorted(r.status_code for r in responses) == [200] * capacity + [409] * (len(JOBS) - capacity)
    for response in responses:
        if response.status_code == 409:
            _conflict(response, ["at_capacity"])
    state = _state(pg)
    assert len([o for o in state["offers"] if o[1] == WA]) == capacity
    assert len(state["events"]) == capacity
    assert state["workload"][WA] == capacity
    assert sum(1 for s in state["jobs"].values() if s[0] == "offered") == capacity


# --- B. different workers ---------------------------------------------------------------------------


def test_dispatch_to_different_workers_does_not_wait(pg: Database, api: TestClient,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    hold = _hold_dispatch(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        holder: Future[Any] = pool.submit(_dispatch(api, "job-0", WA))
        assert hold.holding.wait(WAIT)
        other = pool.submit(_dispatch(api, "job-1", WB))
        _ok(other.result(WAIT))                   # completes while WA's lock is still held
        assert not holder.done()
        assert _lock_waiters(pg, "%") == 0
        hold.release.set()
        _ok(holder.result(WAIT))
    assert _state(pg)["offers"] == [("job-0", WA, "pending"), ("job-1", WB, "pending")]


# --- C. dispatch vs capacity decrease ------------------------------------------------------------------


def test_capacity_decrease_first_then_dispatch(pg: Database, api: TestClient,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """W: max 2, workload 1. The decrease to 1 holds W's lock; dispatch
    evaluated W at 1 of 2, waits, then re-reads 1 of 1 and is refused."""
    _set(pg, WorkerCapacity(worker_id=WA, max_capacity=2), _job("busy", status="accepted", assigned=WA))
    hold = _hold_capacity(monkeypatch)
    update, dispatch = _serialized(pg, hold, _capacity(api, 1), _dispatch(api, "job-0"))
    _ok(update)
    _conflict(dispatch, ["at_capacity"])
    state = _state(pg)
    assert (state["capacity"][WA], state["workload"][WA], state["offers"]) == (1, 1, [])


def test_dispatch_first_then_capacity_decrease(pg: Database, api: TestClient,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """The dispatch holds W's lock; the decrease waits for it. The offer was
    committed within max 2; the later decrease is an explicit operator
    change that never revokes work (Module 26)."""
    _set(pg, WorkerCapacity(worker_id=WA, max_capacity=2), _job("busy", status="accepted", assigned=WA))
    hold = _hold_dispatch(monkeypatch)
    dispatch, update = _serialized(pg, hold, _dispatch(api, "job-0"), _capacity(api, 1))
    _ok(dispatch)
    _ok(update)
    assert update.json()["current_workload"] == 2  # the decrease saw the committed offer
    state = _state(pg)
    assert (state["capacity"][WA], state["workload"][WA]) == (1, 2)
    assert _conflict(_dispatch(api, "job-1")())["details"] == {"exclusion_reasons": ["at_capacity"]}


# --- D. dispatch vs capacity increase ------------------------------------------------------------------


def test_capacity_increase_first_then_dispatch(pg: Database, api: TestClient,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    hold = _hold_capacity(monkeypatch)
    update, dispatch = _serialized(pg, hold, _capacity(api, 2), _dispatch(api, "job-0"))
    _ok(update)
    _ok(dispatch)
    assert (_state(pg)["capacity"][WA], _state(pg)["workload"][WA]) == (2, 1)


def test_dispatch_first_then_capacity_increase(pg: Database, api: TestClient,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    hold = _hold_dispatch(monkeypatch)
    dispatch, update = _serialized(pg, hold, _dispatch(api, "job-0"), _capacity(api, 2))
    _ok(dispatch)
    _ok(update)
    assert update.json()["current_workload"] == 1


# --- E/F. dispatch vs availability -----------------------------------------------------------------


def test_unavailable_first_then_dispatch(pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dispatch evaluated W as available, waits on W's lock while W goes
    unavailable, then re-reads and is refused: never committed on stale
    availability."""
    hold = _hold_availability(monkeypatch)
    update, dispatch = _serialized(pg, hold, _availability(api, "unavailable"), _dispatch(api, "job-0"))
    _ok(update)
    _conflict(dispatch, ["unavailable"])
    assert _state(pg)["offers"] == []


def test_dispatch_first_then_unavailable(pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The availability change waits for the dispatch; the offer was made
    while W was available, and is not revoked by the later change."""
    hold = _hold_dispatch(monkeypatch)
    dispatch, update = _serialized(pg, hold, _dispatch(api, "job-0"), _availability(api, "unavailable"))
    _ok(dispatch)
    _ok(update)
    state = _state(pg)
    assert (state["offers"], state["availability"][WA]) == ([("job-0", WA, "pending")], "unavailable")


def test_available_update_first_then_dispatch(pg: Database, api: TestClient,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    hold = _hold_availability(monkeypatch)
    update, dispatch = _serialized(pg, hold, _availability(api, "available"), _dispatch(api, "job-0"))
    _ok(update)
    _ok(dispatch)


def test_restored_availability_is_not_used_before_it_commits(pg: Database, api: TestClient,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """W on break; W's switch to available is held uncommitted. Dispatch
    reads only committed state: refused at evaluation (no lock wait), and
    succeeds once the change has committed."""
    _set(pg, WorkerAvailability(worker_id=WA, status="on_break"))
    hold = _hold_availability(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        update = pool.submit(_availability(api, "available"))
        assert hold.holding.wait(WAIT)
        _conflict(pool.submit(_dispatch(api, "job-0")).result(WAIT))
        hold.release.set()
        _ok(update.result(WAIT))
    _ok(_dispatch(api, "job-0")())


# --- H. Module 44 job-side race on PostgreSQL ----------------------------------------------------------------


def test_same_job_to_two_workers(pg: Database, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Different worker locks, same job: the second waits on the JOB row in
    its guarded UPDATE and then matches nothing — a 409, no IntegrityError."""
    hold = _hold_dispatch(monkeypatch)
    first, second = _serialized(pg, hold, _dispatch(api, "job-0", WA), _dispatch(api, "job-0", WB),
                                waits_on=JOB_UPDATE)
    _ok(first)
    assert _conflict(second)["message"] == "This job is not available for dispatch."
    state = _state(pg)
    assert state["offers"] == [("job-0", WA, "pending")]
    assert state["events"] == [("job-0", "offered")]
