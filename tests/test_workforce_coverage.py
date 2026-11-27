"""Module 32: territory coverage segmented by workforce type.

Setup (all available, capacity 3):
  w-e1  employee       cleaning, electrical
  w-e2  employee       cleaning
  w-v1  vendor_worker  cleaning, plumbing
  w-v2  vendor_worker  plumbing skill, qualification still in progress
Territories t-north (N), t-south (S), t-east (E); no assignments until a
test makes them."""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.workers.models import Worker
from tests.conftest import bearer, schedule_every_day

OPS = bearer("dev-operations:ops-1")
ROOT = "/api/v1/dev/operations"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
E1, E2, V1, V2 = "w-e1", "w-e2", "w-v1", "w-v2"
NORTH, SOUTH, EAST = "t-north", "t-south", "t-east"
EMPLOYEE, VENDOR = "employee", "vendor_worker"


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    workers = {E1: (EMPLOYEE, ["cleaning", "electrical"]), E2: (EMPLOYEE, ["cleaning"]),
               V1: (VENDOR, ["cleaning", "plumbing"]), V2: (VENDOR, [])}
    for worker_id, (workforce_type, services) in workers.items():
        with seeded_database.session_factory() as session, session.begin():
            session.merge(Worker(id=worker_id, workforce_type=workforce_type, name=worker_id,
                                 phone=f"p-{worker_id}", service_category="Cleaning", active=True))
        with seeded_database.session_factory() as session, session.begin():
            session.merge(WorkerAvailability(worker_id=worker_id, status="available"))
            session.merge(WorkerCapacity(worker_id=worker_id, max_capacity=3))
            for service_id in services:
                _qualify(session, worker_id, service_id)
    with seeded_database.session_factory() as session, session.begin():
        _qualify(session, V2, "plumbing", qualification="in_progress")
    schedule_every_day(seeded_database, E1, E2, V1, V2, "w-1001", "w-2002")
    for territory_id, code in ((NORTH, "N"), (SOUTH, "S"), (EAST, "E")):
        assert api.put(f"{ROOT}/territories/{territory_id}", headers=OPS,
                       json={"name": territory_id, "code": code}).status_code == 200


def _qualify(session: Any, worker_id: str, service_id: str, qualification: str = "approved") -> None:
    session.merge(WorkerSkill(id=f"s-{worker_id}-{service_id}", worker_id=worker_id, service_id=service_id,
                              level="basic", status="active"))
    session.merge(WorkerQualification(id=f"q-{worker_id}-{service_id}", worker_id=worker_id,
                                      service_id=service_id, status=qualification,
                                      approved_at=NOW if qualification == "approved" else None))


def _assign(api: TestClient, territory_id: str, *worker_ids: str, active: bool = True) -> None:
    for worker_id in worker_ids:
        assert api.put(f"{ROOT}/workers/{worker_id}/territories/{territory_id}", headers=OPS,
                       json={"active": active}).status_code == 200


def _get(api: TestClient, path: str, **params: str) -> Any:
    response = api.get(f"{ROOT}{path}", headers=OPS, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _segments(body: dict[str, Any]) -> dict[str, tuple[int, list[str], list[str]]]:
    """workforce type -> (worker_count, workers, services)."""
    return {t: (s["worker_count"], s["workers"], s["services"]) for t, s in body["workforce"].items()}


def _set(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


# --- Structural coverage by workforce type ---------------------------------------------------


def test_employee_only_territory(api: TestClient) -> None:
    _assign(api, NORTH, E1, E2)
    body = _get(api, f"/territories/{NORTH}/coverage")
    assert _segments(body) == {EMPLOYEE: (2, [E1, E2], ["cleaning", "electrical"]), VENDOR: (0, [], [])}
    assert body["workforce_coverage"] == {"cleaning": "employee_only", "electrical": "employee_only",
                                          "ac servicing": "neither", "plumbing": "neither"}


def test_vendor_only_territory(api: TestClient) -> None:
    _assign(api, SOUTH, V1, V2)
    body = _get(api, f"/territories/{SOUTH}/coverage")
    assert _segments(body) == {EMPLOYEE: (0, [], []), VENDOR: (2, [V1, V2], ["cleaning", "plumbing"])}
    assert body["workforce_coverage"] == {"cleaning": "vendor_only", "electrical": "neither",
                                          "ac servicing": "neither", "plumbing": "vendor_only"}


def test_mixed_territory_keeps_segments_separate(api: TestClient) -> None:
    _assign(api, EAST, E1, E2, V1, V2)
    body = _get(api, f"/territories/{EAST}/coverage")
    assert _segments(body) == {EMPLOYEE: (2, [E1, E2], ["cleaning", "electrical"]),
                               VENDOR: (2, [V1, V2], ["cleaning", "plumbing"])}
    assert (body["worker_count"], body["services"]) == (4, ["cleaning", "electrical", "plumbing"])  # unchanged
    assert body["workforce_coverage"] == {"cleaning": "both", "electrical": "employee_only",
                                          "ac servicing": "neither", "plumbing": "vendor_only"}


def test_service_coverage_per_workforce_type(api: TestClient) -> None:
    _assign(api, EAST, E1, E2, V1, V2)
    items = {s["service_id"]: s for s in _get(api, f"/territories/{EAST}/services")["items"]}
    segments = {sid: {t: (seg["eligible_worker_count"], seg["workers"]) for t, seg in s["workforce"].items()}
                for sid, s in items.items()}
    assert segments == {
        "cleaning": {EMPLOYEE: (2, [E1, E2]), VENDOR: (1, [V1])},
        "electrical": {EMPLOYEE: (1, [E1]), VENDOR: (0, [])},
        "ac servicing": {EMPLOYEE: (0, []), VENDOR: (0, [])},
        # V2 has the plumbing skill but no approved qualification.
        "plumbing": {EMPLOYEE: (0, []), VENDOR: (1, [V1])},
    }
    assert [items[sid]["workforce_coverage"] for sid in items] == ["both", "employee_only", "neither", "vendor_only"]


def test_inactive_worker_assignment_and_territory_do_not_count(api: TestClient, seeded_database: Database) -> None:
    _assign(api, NORTH, E1, V1)
    _assign(api, NORTH, E2, active=False)
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, V1).active = False  # type: ignore[union-attr]
    assert _segments(_get(api, f"/territories/{NORTH}/coverage")) == {
        EMPLOYEE: (1, [E1], ["cleaning", "electrical"]), VENDOR: (0, [], [])}
    api.put(f"{ROOT}/territories/{NORTH}", headers=OPS, json={"active": False})
    assert _segments(_get(api, f"/territories/{NORTH}/coverage")) == {EMPLOYEE: (0, [], []), VENDOR: (0, [], [])}


def test_workforce_type_comes_from_the_worker_record(api: TestClient, seeded_database: Database) -> None:
    _assign(api, NORTH, E2)
    assert _segments(_get(api, f"/territories/{NORTH}/coverage"))[EMPLOYEE][0] == 1
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, E2).workforce_type = VENDOR  # type: ignore[union-attr]
    # The assignment row is untouched; only the worker record changed.
    assert _segments(_get(api, f"/territories/{NORTH}/coverage")) == {
        EMPLOYEE: (0, [], []), VENDOR: (1, [E2], ["cleaning"])}


# --- Filter ----------------------------------------------------------------------------------


def test_filter_returns_only_the_requested_workforce_type(api: TestClient) -> None:
    _assign(api, EAST, E1, E2, V1, V2)
    body = _get(api, f"/territories/{EAST}/coverage", workforce_type=VENDOR)
    assert (body["worker_count"], body["workers"], body["services"]) == (2, [V1, V2], ["cleaning", "plumbing"])
    assert list(body["workforce"]) == [VENDOR]
    workers = _get(api, f"/territories/{EAST}/workers", workforce_type=EMPLOYEE)["items"]
    assert [(w["worker_id"], w["workforce_type"]) for w in workers] == [(E1, EMPLOYEE), (E2, EMPLOYEE)]
    cleaning = _get(api, f"/territories/{EAST}/services", workforce_type=VENDOR)["items"][0]
    assert (cleaning["service_id"], cleaning["workers"], list(cleaning["workforce"])) == ("cleaning", [V1], [VENDOR])
    listed = {t["territory_id"]: t["workers"] for t in _get(api, "/territories", workforce_type=EMPLOYEE)["items"]}
    assert listed == {EAST: [E1, E2], NORTH: [], SOUTH: []}


def test_no_filter_returns_both_segments(api: TestClient) -> None:
    for path in ("/territories", "/territories/uncovered", "/territories/coverage-gaps"):
        for item in _get(api, path)["items"]:
            assert list(item["workforce"]) == [EMPLOYEE, VENDOR]
    assert list(_get(api, f"/territories/{NORTH}/services")["items"][0]["workforce"]) == [EMPLOYEE, VENDOR]
    assert list(_get(api, f"/territories/{NORTH}/services/cleaning/coverage")["workforce"]) == [EMPLOYEE, VENDOR]


def test_uncovered_and_gaps_by_workforce_type(api: TestClient) -> None:
    _assign(api, NORTH, E1, E2)
    _assign(api, SOUTH, V1)
    ids = lambda path, **p: [t["territory_id"] for t in _get(api, path, **p)["items"]]  # noqa: E731
    assert ids("/territories/uncovered") == [EAST]
    assert ids("/territories/uncovered", workforce_type=EMPLOYEE) == [EAST, SOUTH]
    assert ids("/territories/uncovered", workforce_type=VENDOR) == [EAST, NORTH]
    gaps = {t["territory_id"]: t["missing_services"]
            for t in _get(api, "/territories/coverage-gaps", workforce_type=VENDOR)["items"]}
    assert gaps[SOUTH] == ["electrical", "ac servicing"]
    assert gaps[NORTH] == ["cleaning", "electrical", "ac servicing", "plumbing"]


@pytest.mark.parametrize("path", ["/territories", "/territories/uncovered", "/territories/coverage-gaps",
                                  f"/territories/{NORTH}/coverage", f"/territories/{NORTH}/workers",
                                  f"/territories/{NORTH}/services", f"/territories/{NORTH}/services/cleaning/coverage"])
@pytest.mark.parametrize("value", ["vendor", "EMPLOYEE", "contractor", ""])
def test_invalid_workforce_type_is_rejected(api: TestClient, path: str, value: str) -> None:
    response = api.get(f"{ROOT}{path}", headers=OPS, params={"workforce_type": value})
    assert response.status_code == 422


# --- Structural vs current dispatchability ----------------------------------------------------


def _service(api: TestClient, territory_id: str, service_id: str, **params: str) -> dict[str, Any]:
    return _get(api, f"/territories/{territory_id}/services/{service_id}/coverage", **params)  # type: ignore[no-any-return]


def _dispatch_segments(body: dict[str, Any]) -> dict[str, tuple[bool, int, bool, list[str]]]:
    return {t: (s["structurally_covered"], s["eligible_worker_count"], s["currently_dispatchable"],
                s["dispatchable_workers"]) for t, s in body["workforce"].items()}


def test_dispatchability_is_separated_by_workforce_type(api: TestClient, seeded_database: Database) -> None:
    _assign(api, EAST, E1, E2, V1)
    _set(seeded_database, WorkerAvailability(worker_id=E2, status="on_break"))
    body = _service(api, EAST, "cleaning")
    assert _dispatch_segments(body) == {EMPLOYEE: (True, 2, True, [E1]), VENDOR: (True, 1, True, [V1])}
    assert body["dispatchable_workers"] == [E1, V1]
    filtered = _service(api, EAST, "cleaning", workforce_type=VENDOR)
    assert (filtered["eligible_worker_count"], filtered["dispatchable_workers"]) == (1, [V1])


def test_unavailable_segment_stays_structurally_covered(api: TestClient, seeded_database: Database) -> None:
    _assign(api, EAST, E1, V1)
    _set(seeded_database, WorkerAvailability(worker_id=V1, status="unavailable"))
    body = _service(api, EAST, "cleaning")
    assert _dispatch_segments(body)[VENDOR] == (True, 1, False, [])
    assert body["workforce_coverage"] == "both"  # structural


def test_at_capacity_segment_stays_structurally_covered(api: TestClient, seeded_database: Database) -> None:
    _assign(api, EAST, E1, V1)
    _set(seeded_database, WorkerCapacity(worker_id=E1, max_capacity=1),
         WorkerAvailability(worker_id="w-1001", status="unavailable"))
    # E1 ranks first for job-1005 (no territory, cleaning); the live offer fills E1's capacity.
    offer = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    assert offer.json()["offer"]["worker_id"] == E1
    body = _service(api, EAST, "cleaning")
    assert _dispatch_segments(body) == {EMPLOYEE: (True, 1, False, []), VENDOR: (True, 1, True, [V1])}
    assert _get(api, f"/territories/{EAST}/coverage")["workforce"][EMPLOYEE]["services"] == ["cleaning", "electrical"]


def test_dispatchability_keeps_the_dispatch_ranking(api: TestClient, seeded_database: Database) -> None:
    """Segments are the dispatch order, filtered — no workforce preference."""
    _assign(api, EAST, E1, E2, V1, "w-1001")
    _set(seeded_database, WorkerCapacity(worker_id=E1, max_capacity=1))
    assert api.put(f"{ROOT}/jobs/job-1005/territory", headers=OPS, json={"territory_id": EAST}).status_code == 200
    preview = api.post("/api/v1/dev/dispatch/jobs/job-1005/preview", headers=OPS).json()["candidates"]
    ranked = [c["worker_id"] for c in preview if not c["exclusion_reasons"]]
    body = _service(api, EAST, "cleaning")
    assert body["dispatchable_workers"] == ranked
    types = {c["worker_id"]: c["workforce_type"] for c in preview}
    for workforce_type, segment in body["workforce"].items():
        assert segment["dispatchable_workers"] == [w for w in ranked if types[w] == workforce_type]
    # Actual dispatch still takes the top-ranked worker, whatever their type.
    assert api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS,
                    json={"valid_for_minutes": 30}).json()["offer"]["worker_id"] == ranked[0]


# --- Authorization and read-only ---------------------------------------------------------------


@pytest.mark.parametrize("token", ["dev:w-e1:employee", "dev:w-v1:vendor_worker", "dev-customer:job-1005"])
def test_workers_cannot_read_segmented_coverage(api: TestClient, token: str) -> None:
    for path in ("/territories", f"/territories/{NORTH}/coverage", f"/territories/{NORTH}/services/cleaning/coverage"):
        response = api.get(f"{ROOT}{path}", headers=bearer(token), params={"workforce_type": EMPLOYEE})
        assert response.status_code == 403, path


def test_segmented_coverage_queries_change_nothing(api: TestClient, seeded_database: Database) -> None:
    _assign(api, EAST, E1, V1)
    _assign(api, NORTH, V2, active=False)
    api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    tables = ["workers", "service_territories", "worker_service_territories", "jobs", "job_offers", "job_events",
              "worker_availability", "worker_capacity", "worker_skills", "worker_qualifications"]

    def snapshot() -> dict[str, list[Any]]:
        with seeded_database.engine.connect() as connection:
            return {t: [tuple(r) for r in connection.execute(text(f"SELECT * FROM {t} ORDER BY 1"))] for t in tables}

    before = snapshot()
    for params in ({}, {"workforce_type": EMPLOYEE}, {"workforce_type": VENDOR}):
        for path in ("/territories", "/territories/uncovered", "/territories/coverage-gaps",
                     f"/territories/{EAST}/coverage", f"/territories/{EAST}/workers", f"/territories/{EAST}/services",
                     f"/territories/{EAST}/services/cleaning/coverage"):
            _get(api, path, **params)
    assert snapshot() == before
