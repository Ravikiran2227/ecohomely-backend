"""Module 26: worker availability (worker-set) and capacity (read-only to the
worker; max set by operations; workload derived), and how dispatch reads
them — missing operational data is never dispatchable."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.jobs.models import Job
from app.offers.models import JobOffer
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

AVAILABILITY = "/api/v1/worker/availability"
CAPACITY = "/api/v1/worker/capacity"
OPS = bearer("dev-operations:ops-1")
SET_CAPACITY = "/api/v1/dev/operations/workers/w-1001/capacity"
PREVIEW = "/api/v1/dev/dispatch/jobs/job-1005/preview"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clock(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    schedule_every_day(seeded_database, "w-1001", "w-2002")


def _row(db: Database, model: Any, worker_id: str = "w-1001") -> Any:
    with db.session_factory() as session:
        return session.get(model, worker_id)


def _delete(db: Database, model: Any, worker_id: str = "w-1001") -> None:
    with db.session_factory() as session, session.begin():
        session.execute(delete(model).where(model.worker_id == worker_id))


def _candidate(api: TestClient, worker_id: str = "w-1001") -> dict[str, Any]:
    return {c["worker_id"]: c for c in api.post(PREVIEW, headers=OPS).json()["candidates"]}[worker_id]


# --- Availability -----------------------------------------------------------------


def test_get_availability_returns_the_session_workers_record(api: TestClient) -> None:
    body = api.get(AVAILABILITY, headers=VENDOR).json()
    assert (body["worker_id"], body["workforce_type"], body["status"]) == ("w-1001", "vendor_worker", "available")
    assert datetime.fromisoformat(body["as_of"]) == NOW
    assert api.get(AVAILABILITY, headers=EMPLOYEE).json()["worker_id"] == "w-2002"


@pytest.mark.parametrize("status", ["available", "unavailable", "on_break"])
def test_worker_sets_each_status_with_server_time(api: TestClient, seeded_database: Database, status: str) -> None:
    response = api.put(AVAILABILITY, headers=VENDOR, json={"status": status, "reason": "  Lunch  "})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["reason"]) == (status, "Lunch")
    assert datetime.fromisoformat(body["updated_at"]) == NOW
    stored = _row(seeded_database, WorkerAvailability)
    assert stored.status == status
    assert stored.updated_at.replace(tzinfo=stored.updated_at.tzinfo or UTC) == NOW
    assert api.get(AVAILABILITY, headers=VENDOR).json()["status"] == status


def test_first_update_creates_the_record(api: TestClient, seeded_database: Database) -> None:
    _delete(seeded_database, WorkerAvailability)
    assert api.get(AVAILABILITY, headers=VENDOR).json()["status"] is None
    assert api.put(AVAILABILITY, headers=VENDOR, json={"status": "on_break"}).json()["status"] == "on_break"
    assert _row(seeded_database, WorkerAvailability).status == "on_break"


@pytest.mark.parametrize(
    "body",
    [None, {}, {"status": "sleeping"}, {"status": "AVAILABLE"}, {"status": "available", "worker_id": "w-2002"},
     {"status": "available", "start_time": "2030-01-01T10:00:00Z"}, {"status": "available", "reason": "x" * 501}],
)
def test_invalid_availability_update_is_422_and_changes_nothing(
    api: TestClient, seeded_database: Database, body: object
) -> None:
    response = api.put(AVAILABILITY, headers=VENDOR, json=body)
    assert response.status_code == 422 and response.json()["error"]["code"] == "validation"
    assert _row(seeded_database, WorkerAvailability).status == "available"
    assert _row(seeded_database, WorkerAvailability, "w-2002").status == "available"


def test_a_worker_only_changes_their_own_availability(api: TestClient, seeded_database: Database) -> None:
    api.put(AVAILABILITY, headers=EMPLOYEE, json={"status": "unavailable"})
    assert _row(seeded_database, WorkerAvailability, "w-2002").status == "unavailable"
    assert _row(seeded_database, WorkerAvailability).status == "available"


@pytest.mark.parametrize("method", ["get", "put"])
def test_availability_requires_a_worker_session(api: TestClient, method: str) -> None:
    kwargs = {"json": {"status": "available"}} if method == "put" else {}
    for headers in ({}, bearer("nope"), OPS, bearer("dev-customer:job-1001")):
        assert getattr(api, method)(AVAILABILITY, headers=headers, **kwargs).status_code == 401


def test_inactive_worker_cannot_change_availability(api: TestClient, seeded_database: Database) -> None:
    from app.workers.models import Worker

    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, "w-1001").active = False  # type: ignore[union-attr]
    assert api.put(AVAILABILITY, headers=VENDOR, json={"status": "unavailable"}).status_code == 403
    assert _row(seeded_database, WorkerAvailability).status == "available"


# --- Capacity ------------------------------------------------------------------------


def test_get_capacity_derives_the_workload(api: TestClient) -> None:
    body = api.get(CAPACITY, headers=VENDOR).json()
    # job-1001 and job-1003: assigned + pending offers, each counted once.
    assert (body["max_capacity"], body["current_workload"], body["has_capacity"]) == (3, 2, True)
    assert body["worker_id"] == "w-1001" and datetime.fromisoformat(body["as_of"]) == NOW


def test_workload_follows_jobs_and_live_offers(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.get(Job, "job-1001").status = "evidence_submitted"  # type: ignore[union-attr]  # no longer open
        session.get(JobOffer, "offer-1001").status = "rejected"  # type: ignore[union-attr]
        session.get(JobOffer, "offer-1001").rejection_reason = "x"  # type: ignore[union-attr]
        session.get(JobOffer, "offer-1001").response_at = NOW  # type: ignore[union-attr]
        session.add(JobOffer(id="o-live", job_id="job-1004", worker_id="w-1001", offered_at=NOW,
                             expires_at=NOW + timedelta(hours=1), status="pending", priority="low"))
        # job-1005 has no other offer (one pending offer per job, Module 29)
        session.add(JobOffer(id="o-expired", job_id="job-1005", worker_id="w-1001", offered_at=NOW - timedelta(hours=2),
                             expires_at=NOW - timedelta(minutes=1), status="pending", priority="high"))
    # job-1003 (open) + job-1004 (live offer); job-1001 finished, job-1005 offer expired.
    assert api.get(CAPACITY, headers=VENDOR).json()["current_workload"] == 2


def test_capacity_without_a_record_reads_as_not_set(api: TestClient, seeded_database: Database) -> None:
    _delete(seeded_database, WorkerCapacity)
    body = api.get(CAPACITY, headers=VENDOR).json()
    assert (body["max_capacity"], body["has_capacity"], body["updated_at"]) == (None, False, None)
    assert body["current_workload"] == 2


def test_workers_cannot_change_capacity_or_workload(api: TestClient, seeded_database: Database) -> None:
    for method in ("put", "post", "patch"):
        assert getattr(api, method)(CAPACITY, headers=VENDOR, json={"max_capacity": 10}).status_code == 405
    assert api.put(SET_CAPACITY, headers=VENDOR, json={"max_capacity": 10}).status_code == 403
    assert _row(seeded_database, WorkerCapacity).max_capacity == 3


def test_capacity_requires_a_worker_session(api: TestClient) -> None:
    assert api.get(CAPACITY).status_code == 401
    assert api.get(CAPACITY, headers=OPS).status_code == 401


# --- Operations: max capacity ---------------------------------------------------------


def test_operations_set_max_capacity(api: TestClient, seeded_database: Database) -> None:
    response = api.put(SET_CAPACITY, headers=OPS, json={"max_capacity": 5})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["max_capacity"], body["current_workload"], body["has_capacity"]) == (5, 2, True)
    assert datetime.fromisoformat(body["updated_at"]) == NOW
    assert api.get(CAPACITY, headers=VENDOR).json()["max_capacity"] == 5


def test_operations_create_a_missing_capacity_record(api: TestClient, seeded_database: Database) -> None:
    _delete(seeded_database, WorkerCapacity)
    assert api.put(SET_CAPACITY, headers=OPS, json={"max_capacity": 2}).json()["has_capacity"] is False  # 2 >= 2
    assert _row(seeded_database, WorkerCapacity).max_capacity == 2


@pytest.mark.parametrize("body", [None, {}, {"max_capacity": 0}, {"max_capacity": -1}, {"max_capacity": 21},
                                  {"max_capacity": "lots"}, {"max_capacity": 3, "current_workload": 0}])
def test_invalid_max_capacity_is_422(api: TestClient, seeded_database: Database, body: object) -> None:
    assert api.put(SET_CAPACITY, headers=OPS, json=body).status_code == 422
    assert _row(seeded_database, WorkerCapacity).max_capacity == 3


def test_max_capacity_bounds_are_inclusive(api: TestClient) -> None:
    for value in (1, 20):
        assert api.put(SET_CAPACITY, headers=OPS, json={"max_capacity": value}).status_code == 200


def test_only_operations_may_set_max_capacity(api: TestClient, seeded_database: Database) -> None:
    body = {"max_capacity": 9}
    assert api.put(SET_CAPACITY, json=body).status_code == 401
    for headers in (VENDOR, EMPLOYEE, bearer("dev-customer:job-1001"), bearer("dev-quality:qa-1")):
        assert api.put(SET_CAPACITY, headers=headers, json=body).status_code == 403
    assert api.put("/api/v1/dev/operations/workers/w-9999/capacity", headers=OPS, json=body).status_code == 404
    assert _row(seeded_database, WorkerCapacity).max_capacity == 3


def test_no_capacity_table_is_written_for_workload(api: TestClient, seeded_database: Database) -> None:
    api.put(SET_CAPACITY, headers=OPS, json={"max_capacity": 4})
    with seeded_database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkerCapacity)) == 2
    assert {c.name for c in WorkerCapacity.__table__.columns} == {"worker_id", "max_capacity", "created_at",
                                                                   "updated_at"}


# --- Dispatch reads the persisted state -----------------------------------------------


def test_available_with_capacity_is_dispatchable(api: TestClient) -> None:
    candidate = _candidate(api)
    assert (candidate["availability_status"], candidate["has_capacity"], candidate["exclusion_reasons"]) == (
        "available", True, [])


def test_missing_availability_is_excluded(api: TestClient, seeded_database: Database) -> None:
    _delete(seeded_database, WorkerAvailability)
    candidate = _candidate(api)
    assert (candidate["availability_status"], candidate["exclusion_reasons"]) == (None, ["availability_not_set"])


def test_missing_capacity_is_excluded(api: TestClient, seeded_database: Database) -> None:
    _delete(seeded_database, WorkerCapacity)
    candidate = _candidate(api)
    assert (candidate["max_capacity"], candidate["exclusion_reasons"]) == (None, ["capacity_not_set"])


@pytest.mark.parametrize("status", ["unavailable", "on_break"])
def test_worker_set_status_excludes_from_dispatch(api: TestClient, status: str) -> None:
    api.put(AVAILABILITY, headers=VENDOR, json={"status": status})
    candidate = _candidate(api)
    assert (candidate["availability_status"], candidate["exclusion_reasons"]) == (status, ["unavailable"])
    api.put(AVAILABILITY, headers=VENDOR, json={"status": "available"})
    assert _candidate(api)["exclusion_reasons"] == []


def test_operations_capacity_change_is_seen_by_dispatch(api: TestClient) -> None:
    api.put(SET_CAPACITY, headers=OPS, json={"max_capacity": 2})  # workload is 2
    assert _candidate(api)["exclusion_reasons"] == ["at_capacity"]
    api.put(SET_CAPACITY, headers=OPS, json={"max_capacity": 3})
    assert _candidate(api)["exclusion_reasons"] == []


def test_offer_refused_when_operational_data_is_missing(api: TestClient, seeded_database: Database) -> None:
    _delete(seeded_database, WorkerAvailability)
    response = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS,
                        json={"worker_id": "w-1001", "valid_for_minutes": 30})
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"exclusion_reasons": ["availability_not_set"]}
