"""Module 54 hotfix G7: Operations validation on REAL PostgreSQL.

`validate_customer_job` locks the job row with `SELECT … FOR UPDATE`.
`Job.assigned_worker` is a joined load (a LEFT OUTER JOIN to `workers`), and
PostgreSQL refuses FOR UPDATE on the nullable side of an outer join, so the
lock is scoped to the job (`with_for_update(of=Job)`). SQLite has no row
locks, so only a real PostgreSQL shows the defect and its fix.

Runs only when `ECOHOMELY_TEST_POSTGRES_URL` points at a disposable
PostgreSQL database (the schema is dropped and recreated per test), e.g.

    ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e

Requests are real HTTP calls through the app; the race tests run them
concurrently and observe the waiter blocked on the job-row lock in
`pg_stat_activity`. Nothing here is simulated."""

import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import exc, select, text

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers import service as customer_service
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.offers.models import JobOffer
from app.territories.models import ServiceTerritory
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.disposable_db import disposable_postgres_url

# Set only to a provably disposable database (`tests/disposable_db.py`).
PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")

OPS = bearer("dev-operations:ops-1")
OPS_B = bearer("dev-operations:ops-2")
CUSTOMER = bearer("dev-customer-account:cust-1")
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
WAIT = 20.0
ACTIVE, CLOSED = "terr-active", "terr-closed"


# --- Fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def pg() -> Iterator[Database]:
    assert PG_URL
    database = Database(PG_URL)
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        # A worker exists, so the joined `assigned_worker` load has a real table to outer-join.
        session.add(Worker(id="w-1", workforce_type="employee", name="W", phone="p-w-1",
                           service_category="Cleaning", active=True))
        session.add(Customer(id="cust-1", name="Test Customer", active=True))
        session.add_all([ServiceTerritory(id=ACTIVE, name="Active", code="ACT", active=True),
                         ServiceTerritory(id=CLOSED, name="Closed", code="CLS", active=False)])
    yield database
    Base.metadata.drop_all(database.engine)
    database.dispose()


@pytest.fixture
def api(pg: Database) -> Iterator[TestClient]:
    app = create_app(make_settings(), database=pg, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _requested_job(api: TestClient, key: str = "pg-test-key-1") -> str:
    """A customer-created REQUESTED job, through the real customer API."""
    response = api.post("/api/v1/dev/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": key}, json={
        "service_id": "cleaning", "package_name": "Deep Clean",
        "scheduled_at": (NOW + timedelta(days=2)).isoformat(), "estimated_duration_minutes": 120,
        "address": "1 Test Street", "area": "Test Area", "latitude": 12.97, "longitude": 77.64})
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "requested"
    return str(response.json()["id"])


def _set_territory(api: TestClient, job_id: str, territory_id: str) -> None:
    response = api.put(f"/api/v1/dev/operations/jobs/{job_id}/territory", headers=OPS,
                       json={"territory_id": territory_id})
    assert response.status_code == 200, response.text


def _validate(api: TestClient, job_id: str, headers: dict[str, str] = OPS) -> Callable[[], Any]:
    return lambda: api.post(f"/api/v1/dev/operations/jobs/{job_id}/validate", headers=headers)


def _job(pg: Database, job_id: str) -> Job:
    with pg.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job


def _events(pg: Database, job_id: str) -> list[tuple[str, str | None, str | None]]:
    with pg.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status) for e in session.scalars(
            select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _offers(pg: Database, job_id: str) -> int:
    with pg.session_factory() as session:
        return len(session.scalars(select(JobOffer).where(JobOffer.job_id == job_id)).all())


REQUESTED_ONLY = [("requested", None, "requested")]
RELEASED = [("requested", None, "requested"), ("validated", "requested", "validated"),
            ("dispatch_ready", "validated", "ready_for_dispatch")]


# --- The defect and the fix --------------------------------------------------------------------


def test_the_job_lock_is_scoped_to_the_job_row(pg: Database, api: TestClient) -> None:
    """The precondition of G7 and its fix, on PostgreSQL itself: with the
    joined `assigned_worker` load, an unscoped FOR UPDATE is refused; the
    lock scoped to the job (`of=Job`) is accepted."""
    assert Job.assigned_worker.property.lazy == "joined"
    job_id = _requested_job(api)
    with pg.session_factory() as session, session.begin():
        with pytest.raises(exc.NotSupportedError, match="nullable side of an outer join"):
            session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    with pg.session_factory() as session, session.begin():
        locked = select(Job).where(Job.id == job_id).with_for_update(of=Job)
        assert "FOR UPDATE OF jobs" in str(locked.compile(dialect=pg.engine.dialect))
        assert session.scalar(locked) is not None


# --- Success -------------------------------------------------------------------------------------


def test_validation_succeeds_on_postgresql(pg: Database, api: TestClient) -> None:
    job_id = _requested_job(api)
    _set_territory(api, job_id, ACTIVE)

    response = _validate(api, job_id)()

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["territory_id"], body["assigned_worker_id"]) == ("ready_for_dispatch", ACTIVE, None)
    job = _job(pg, job_id)
    assert (job.status, job.territory_id, job.assigned_worker_id) == ("ready_for_dispatch", ACTIVE, None)
    assert _offers(pg, job_id) == 0
    assert _events(pg, job_id) == RELEASED
    with pg.session_factory() as session:
        validated, ready = session.scalars(select(JobEvent).where(
            JobEvent.job_id == job_id, JobEvent.event_type.in_(["validated", "dispatch_ready"]))
            .order_by(JobEvent.id)).all()
        assert (validated.actor_type, validated.details) == (
            "system", {"requested_by": "ops-1", "territory_id": ACTIVE})
        assert (ready.actor_type, ready.details) == ("system", {"requested_by": "ops-1"})


# --- Failures leave nothing behind ---------------------------------------------------------------


def _deactivate_customer(pg: Database) -> None:
    with pg.session_factory() as session, session.begin():
        customer = session.get(Customer, "cust-1")
        assert customer is not None
        customer.active = False


@pytest.mark.parametrize(("territory", "inactive_customer", "failures"), [
    (None, False, ["territory_missing"]),
    (CLOSED, False, ["territory_inactive"]),
    (ACTIVE, True, ["customer_inactive"]),
    (CLOSED, True, ["customer_inactive", "territory_inactive"]),
])
def test_a_failed_validation_writes_nothing(pg: Database, api: TestClient, territory: str | None,
                                            inactive_customer: bool, failures: list[str]) -> None:
    job_id = _requested_job(api)
    if territory is not None:
        _set_territory(api, job_id, territory)
    if inactive_customer:
        _deactivate_customer(pg)
    before = _job(pg, job_id)

    response = _validate(api, job_id)()

    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"] == {"validation_failures": failures}
    after = _job(pg, job_id)
    assert (after.status, after.territory_id, after.assigned_worker_id, after.updated_at) == (
        "requested", territory, None, before.updated_at)
    assert _events(pg, job_id) == REQUESTED_ONLY
    assert _offers(pg, job_id) == 0


def test_an_unknown_job_is_404_on_postgresql(api: TestClient) -> None:
    response = _validate(api, "job-missing")()
    assert response.status_code == 404, response.text


# --- Concurrency ---------------------------------------------------------------------------------


class _Hold:
    """Pauses the FIRST validation after it has locked the job row (inside
    its transaction, before its checks and writes)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.holding, self.release = Event(), Event()
        original, used = customer_service.validation_failures, []

        def held(*args: Any, **kwargs: Any) -> Any:
            if not used:
                used.append(True)
                self.holding.set()
                assert self.release.wait(WAIT), "holder was never released"
            return original(*args, **kwargs)

        monkeypatch.setattr(customer_service, "validation_failures", held)


def _lock_waiters(pg: Database) -> int:
    """Sessions blocked on a lock while selecting from `jobs`. A plain SELECT
    never waits on a row lock, so this is the validation's
    `SELECT … FROM jobs … FOR UPDATE OF jobs`. Matched by its start, not its
    `FOR UPDATE` clause: `pg_stat_activity.query` is truncated at
    `track_activity_query_size` (1024 bytes by default), and the `jobs` column
    list alone exceeds that since Phase 2.4C."""
    with pg.engine.connect() as connection:
        return connection.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock' "
            "AND query ILIKE 'SELECT jobs.id,%'")).scalar_one()


def _await_lock_waiter(pg: Database) -> None:
    deadline = time.monotonic() + WAIT
    while _lock_waiters(pg) < 1:
        assert time.monotonic() < deadline, "the second validation never waited on the job-row lock"
        time.sleep(0.05)


def test_two_operators_validate_the_same_job(pg: Database, api: TestClient,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Operator A holds the job-row lock; operator B's validation is seen
    BLOCKED on it in PostgreSQL; after A commits, B re-reads the released job
    and gets the existing 409 `current_status`. One set of events."""
    job_id = _requested_job(api)
    _set_territory(api, job_id, ACTIVE)
    hold = _Hold(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_validate(api, job_id, OPS))
        assert hold.holding.wait(WAIT), "the first validation never locked the job"
        second = pool.submit(_validate(api, job_id, OPS_B))
        _await_lock_waiter(pg)
        assert not second.done()  # really blocked, not just slow
        hold.release.set()
        winner, loser = first.result(WAIT), second.result(WAIT)

    assert winner.status_code == 200, winner.text
    assert loser.status_code == 409, loser.text
    error = loser.json()["error"]
    assert (error["message"], error["details"]) == (
        "This job is not awaiting validation.", {"current_status": "ready_for_dispatch"})
    assert _job(pg, job_id).status == "ready_for_dispatch"
    assert _events(pg, job_id) == RELEASED
    assert _offers(pg, job_id) == 0


def test_a_burst_of_validations_releases_the_job_once(pg: Database, api: TestClient) -> None:
    """Eight truly simultaneous validations of one job, released together."""
    job_id = _requested_job(api)
    _set_territory(api, job_id, ACTIVE)
    start = Barrier(8)

    def go(_: int) -> Any:
        start.wait(WAIT)
        return _validate(api, job_id)()

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(go, range(8)))

    assert sorted(r.status_code for r in responses) == [200] + [409] * 7
    for response in responses:
        if response.status_code == 409:
            assert response.json()["error"]["details"] == {"current_status": "ready_for_dispatch"}
    assert _events(pg, job_id) == RELEASED
    assert _offers(pg, job_id) == 0
