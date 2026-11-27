"""Module 31: territory coverage operations — structural territory and
service coverage, kept separate from current dispatchability.

Setup: cleaners w-3003, w-4004, w-5005 (active skill + approved
qualification, available, capacity 3), w-3003 is also an approved
electrician. Territories t-north (N), t-south (S), t-east (E) exist; no
worker is assigned until a test does so. Catalog services: cleaning,
electrical, ac servicing, plumbing."""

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
W3, W4, W5 = "w-3003", "w-4004", "w-5005"
NORTH, SOUTH, EAST = "t-north", "t-south", "t-east"
ALL_SERVICES = ["cleaning", "electrical", "ac servicing", "plumbing"]


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    for worker_id in (W3, W4, W5):
        with seeded_database.session_factory() as session, session.begin():
            session.merge(Worker(id=worker_id, workforce_type="employee", name=f"Name {worker_id}",
                                 phone=f"p-{worker_id}", service_category="Cleaning", active=True))
        with seeded_database.session_factory() as session, session.begin():
            session.merge(WorkerAvailability(worker_id=worker_id, status="available"))
            session.merge(WorkerCapacity(worker_id=worker_id, max_capacity=3))
            _qualify(session, worker_id, "cleaning")
    with seeded_database.session_factory() as session, session.begin():
        _qualify(session, W3, "electrical")
    schedule_every_day(seeded_database, W3, W4, W5, "w-1001", "w-2002")
    for territory_id, code in ((NORTH, "N"), (SOUTH, "S"), (EAST, "E")):
        assert api.put(f"{ROOT}/territories/{territory_id}", headers=OPS,
                       json={"name": f"{territory_id} zone", "code": code}).status_code == 200


def _qualify(session: Any, worker_id: str, service_id: str, skill: str = "active",
             qualification: str = "approved") -> None:
    session.merge(WorkerSkill(id=f"s-{worker_id}-{service_id}", worker_id=worker_id, service_id=service_id,
                              level="basic", status=skill))
    session.merge(WorkerQualification(id=f"q-{worker_id}-{service_id}", worker_id=worker_id,
                                      service_id=service_id, status=qualification,
                                      approved_at=NOW if qualification == "approved" else None))


def _assign(api: TestClient, worker_id: str, territory_id: str, active: bool = True) -> None:
    response = api.put(f"{ROOT}/workers/{worker_id}/territories/{territory_id}", headers=OPS,
                       json={"active": active})
    assert response.status_code == 200, response.text


def _get(api: TestClient, path: str, **params: str) -> Any:
    response = api.get(f"{ROOT}{path}", headers=OPS, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _coverage(api: TestClient, territory_id: str) -> dict[str, Any]:
    return _get(api, f"/territories/{territory_id}/coverage")  # type: ignore[no-any-return]


def _service(api: TestClient, territory_id: str, service_id: str) -> dict[str, Any]:
    return _get(api, f"/territories/{territory_id}/services/{service_id}/coverage")  # type: ignore[no-any-return]


def _set(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


# --- Territory coverage --------------------------------------------------------------------


def test_active_territory_with_active_assignment_is_covered(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    coverage = _coverage(api, NORTH)
    assert {k: coverage[k] for k in ("territory_id", "territory_name", "territory_code", "active",
                                     "worker_count", "workers")} == {
        "territory_id": NORTH, "territory_name": "t-north zone", "territory_code": "N", "active": True,
        "worker_count": 1, "workers": [W3]}
    workers = _get(api, f"/territories/{NORTH}/workers")
    assert workers == {"territory_id": NORTH, "items": [
        {"worker_id": W3, "name": f"Name {W3}", "workforce_type": "employee",
         "services": ["cleaning", "electrical"]}]}


def test_inactive_territory_is_not_covered(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    api.put(f"{ROOT}/territories/{NORTH}", headers=OPS, json={"active": False})
    coverage = _coverage(api, NORTH)
    assert (coverage["active"], coverage["worker_count"], coverage["services"]) == (False, 0, [])
    assert NORTH not in [t["territory_id"] for t in _get(api, "/territories")["items"]]
    assert _service(api, NORTH, "cleaning")["structurally_covered"] is False


def test_inactive_worker_is_not_counted(api: TestClient, seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W4, NORTH)
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, W3).active = False  # type: ignore[union-attr]
    coverage = _coverage(api, NORTH)
    assert (coverage["workers"], coverage["services"]) == ([W4], ["cleaning"])


def test_inactive_assignment_is_not_counted(api: TestClient) -> None:
    _assign(api, W3, NORTH, active=False)
    coverage = _coverage(api, NORTH)
    assert (coverage["worker_count"], coverage["workers"]) == (0, [])
    assert [t["territory_id"] for t in _get(api, "/territories/uncovered")["items"]] == [EAST, NORTH, SOUTH]


def test_territory_with_no_workers_reports_no_coverage(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W4, SOUTH)
    coverage = _coverage(api, EAST)
    assert {k: v for k, v in coverage.items() if k not in ("workforce", "workforce_coverage")} == {
        "territory_id": EAST, "territory_name": "t-east zone", "territory_code": "E", "active": True,
        "worker_count": 0, "service_count": 0, "workers": [], "services": [], "missing_services": ALL_SERVICES}
    assert [t["territory_id"] for t in _get(api, "/territories/uncovered")["items"]] == [EAST]


# --- Service coverage ----------------------------------------------------------------------


def test_skill_without_approved_qualification_or_inactive_skill_is_not_service_coverage(
        api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        _qualify(session, W4, "cleaning", qualification="in_progress")  # training_required
        _qualify(session, W5, "cleaning", skill="inactive")  # inactive skill
    for worker_id in (W3, W4, W5):
        _assign(api, worker_id, NORTH)
    cleaning = {s["service_id"]: s for s in _get(api, f"/territories/{NORTH}/services")["items"]}["cleaning"]
    assert (cleaning["structurally_covered"], cleaning["eligible_worker_count"], cleaning["workers"]) == (
        True, 1, [W3])
    coverage = _coverage(api, NORTH)
    assert coverage["worker_count"] == 3  # territory coverage still counts all three
    workers = {w["worker_id"]: w["services"] for w in _get(api, f"/territories/{NORTH}/workers")["items"]}
    assert workers == {W3: ["cleaning", "electrical"], W4: [], W5: []}


def test_multiple_workers_and_services_are_counted(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        _qualify(session, W5, "plumbing")
    for worker_id in (W3, W4, W5):
        _assign(api, worker_id, NORTH)
    coverage = _coverage(api, NORTH)
    assert (coverage["worker_count"], coverage["service_count"]) == (3, 3)
    assert coverage["services"] == ["cleaning", "electrical", "plumbing"]
    assert coverage["missing_services"] == ["ac servicing"]
    services = {s["service_id"]: (s["eligible_worker_count"], s["workers"])
                for s in _get(api, f"/territories/{NORTH}/services")["items"]}
    assert services == {"cleaning": (3, [W3, W4, W5]), "electrical": (1, [W3]), "ac servicing": (0, []),
                        "plumbing": (1, [W5])}


def test_workers_without_qualified_service_are_a_coverage_gap(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        _qualify(session, W4, "cleaning", qualification="assessment_required")
    _assign(api, W4, SOUTH)
    coverage = _coverage(api, SOUTH)
    assert (coverage["worker_count"], coverage["services"], coverage["missing_services"]) == (
        1, [], ALL_SERVICES)
    assert _service(api, SOUTH, "cleaning")["structurally_covered"] is False
    gaps = {t["territory_id"]: t["missing_services"] for t in _get(api, "/territories/coverage-gaps")["items"]}
    assert gaps[SOUTH] == ALL_SERVICES
    assert SOUTH not in [t["territory_id"] for t in _get(api, "/territories/uncovered")["items"]]


def test_active_territory_list_is_ordered_and_summarised(api: TestClient) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W4, NORTH)
    items = _get(api, "/territories")["items"]
    assert [(t["territory_code"], t["worker_count"], t["service_count"]) for t in items] == [
        ("E", 0, 0), ("N", 2, 2), ("S", 0, 0)]


# --- Structural vs current -----------------------------------------------------------------


def test_unavailable_workers_stay_covered_but_are_not_dispatchable(api: TestClient,
                                                                   seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W4, NORTH)
    _set(seeded_database, WorkerAvailability(worker_id=W3, status="unavailable"),
         WorkerAvailability(worker_id=W4, status="on_break"))
    result = _service(api, NORTH, "cleaning")
    assert {k: v for k, v in result.items() if k not in ("workforce", "workforce_coverage")} == {
        "territory_id": NORTH, "service_id": "cleaning", "structurally_covered": True, "eligible_worker_count": 2,
        "currently_dispatchable": False, "dispatchable_worker_count": 0, "dispatchable_workers": []}
    assert _coverage(api, NORTH)["worker_count"] == 2


def test_capacity_does_not_change_coverage_but_limits_dispatchability(api: TestClient,
                                                                      seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W4, NORTH)
    _set(seeded_database, WorkerCapacity(worker_id=W3, max_capacity=1))
    _set(seeded_database, WorkerAvailability(worker_id="w-1001", status="unavailable"))
    # W3 takes job-1005 (no territory): a live offer is W3's workload, so W3 is at capacity.
    offered = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    assert offered.json()["offer"]["worker_id"] == W3
    result = _service(api, NORTH, "cleaning")
    assert (result["structurally_covered"], result["eligible_worker_count"]) == (True, 2)
    assert (result["currently_dispatchable"], result["dispatchable_workers"]) == (True, [W4])
    _set(seeded_database, WorkerAvailability(worker_id=W4, status="unavailable"))
    result = _service(api, NORTH, "cleaning")
    assert (result["structurally_covered"], result["currently_dispatchable"]) == (True, False)


def test_dispatchability_is_the_dispatch_evaluation(api: TestClient, seeded_database: Database) -> None:
    """Same workers, same order as a real dispatch preview of a job in the
    territory — the existing rules, not a copy of them."""
    for worker_id in (W3, W4, W5, "w-1001"):
        _assign(api, worker_id, NORTH)
    _set(seeded_database, WorkerAvailability(worker_id=W5, status="unavailable"),
         WorkerCapacity(worker_id=W3, max_capacity=1))
    assert api.put(f"{ROOT}/jobs/job-1005/territory", headers=OPS, json={"territory_id": NORTH}).status_code == 200
    preview = api.post("/api/v1/dev/dispatch/jobs/job-1005/preview", headers=OPS).json()["candidates"]
    expected = [c["worker_id"] for c in preview if not c["exclusion_reasons"]]
    result = _service(api, NORTH, "cleaning")
    assert result["dispatchable_workers"] == expected
    assert set(expected) <= set(_coverage(api, NORTH)["workers"])
    assert W5 not in expected


def test_dispatchability_needs_territory_coverage_and_an_active_worker(api: TestClient, seeded_database: Database) -> None:
    """An inactive worker is neither covered nor dispatchable; a worker
    outside the territory is never dispatchable for it."""
    _assign(api, W3, NORTH)
    _assign(api, W4, SOUTH)
    result = _service(api, NORTH, "cleaning")
    assert result["dispatchable_workers"] == [W3]
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, W3).active = False  # type: ignore[union-attr]
    result = _service(api, NORTH, "cleaning")
    assert (result["structurally_covered"], result["currently_dispatchable"]) == (False, False)


# --- Errors and authorization --------------------------------------------------------------


def test_unknown_territory_or_service_is_404(api: TestClient) -> None:
    for path in ("/territories/t-none/coverage", "/territories/t-none/workers", "/territories/t-none/services",
                 "/territories/t-none/services/cleaning/coverage", f"/territories/{NORTH}/services/gardening/coverage"):
        assert api.get(f"{ROOT}{path}", headers=OPS).status_code == 404, path


READ_PATHS = ["/territories", "/territories/uncovered", "/territories/coverage-gaps",
              f"/territories/{NORTH}/coverage", f"/territories/{NORTH}/workers", f"/territories/{NORTH}/services",
              f"/territories/{NORTH}/services/cleaning/coverage"]


@pytest.mark.parametrize("token", ["dev:w-3003:employee", "dev:w-1001:vendor_worker", "dev-customer:job-1005",
                                   "dev-quality:qa-1"])
def test_only_operations_can_read_coverage(api: TestClient, token: str) -> None:
    _assign(api, W3, NORTH)
    for path in READ_PATHS:
        assert api.get(f"{ROOT}{path}", headers=bearer(token)).status_code == 403, path
    assert api.get(f"{ROOT}/territories").status_code == 401


def _snapshot(db: Database) -> dict[str, list[Any]]:
    tables = ["workers", "service_territories", "worker_service_territories", "jobs", "job_offers", "job_events",
              "worker_availability", "worker_capacity", "worker_skills", "worker_qualifications"]
    with db.engine.connect() as connection:
        return {t: [tuple(r) for r in connection.execute(text(f"SELECT * FROM {t} ORDER BY 1"))] for t in tables}


def test_coverage_queries_change_nothing(api: TestClient, seeded_database: Database) -> None:
    _assign(api, W3, NORTH)
    _assign(api, W4, SOUTH, active=False)
    api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    before = _snapshot(seeded_database)
    for path in READ_PATHS + [f"/territories/{SOUTH}/services/plumbing/coverage"]:
        _get(api, path)
    assert _snapshot(seeded_database) == before
