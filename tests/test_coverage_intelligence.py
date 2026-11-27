"""Module 33: workforce coverage decision intelligence — read-only labels
and explanations over the coverage queries and the dispatch evaluation.

Setup (all available, capacity 3):
  w-e1  employee       cleaning (approved)
  w-v1  vendor_worker  cleaning (approved)
  w-n1  employee       no skills
  w-t1  vendor_worker  plumbing skill, qualification in progress
Territories t-mdw "Madhurawada" (MDW), t-gaj "Gajuwaka" (GAJ),
t-emp "Empty" (EMP); no assignments until a test makes them."""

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
E1, V1, N1, T1 = "w-e1", "w-v1", "w-n1", "w-t1"
MDW, GAJ, EMP = "t-mdw", "t-gaj", "t-emp"
EMPLOYEE, VENDOR = "employee", "vendor_worker"
SERVICES = ["cleaning", "electrical", "ac servicing", "plumbing"]


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    workers = {E1: (EMPLOYEE, "cleaning", "approved"), V1: (VENDOR, "cleaning", "approved"),
               N1: (EMPLOYEE, None, None), T1: (VENDOR, "plumbing", "in_progress")}
    for worker_id, (workforce_type, service_id, qualification) in workers.items():
        with seeded_database.session_factory() as session, session.begin():
            session.merge(Worker(id=worker_id, workforce_type=workforce_type, name=worker_id,
                                 phone=f"p-{worker_id}", service_category="Cleaning", active=True))
        with seeded_database.session_factory() as session, session.begin():
            session.merge(WorkerAvailability(worker_id=worker_id, status="available"))
            session.merge(WorkerCapacity(worker_id=worker_id, max_capacity=3))
            if service_id is not None:
                session.merge(WorkerSkill(id=f"s-{worker_id}", worker_id=worker_id, service_id=service_id,
                                          level="basic", status="active"))
                session.merge(WorkerQualification(
                    id=f"q-{worker_id}", worker_id=worker_id, service_id=service_id, status=qualification,
                    approved_at=NOW if qualification == "approved" else None))
    schedule_every_day(seeded_database, E1, V1, N1, T1, "w-1001", "w-2002")
    for territory_id, name, code in ((MDW, "Madhurawada", "MDW"), (GAJ, "Gajuwaka", "GAJ"), (EMP, "Empty", "EMP")):
        assert api.put(f"{ROOT}/territories/{territory_id}", headers=OPS,
                       json={"name": name, "code": code}).status_code == 200


def _assign(api: TestClient, territory_id: str, *worker_ids: str) -> None:
    for worker_id in worker_ids:
        assert api.put(f"{ROOT}/workers/{worker_id}/territories/{territory_id}", headers=OPS,
                       json={"active": True}).status_code == 200


def _set(db: Database, *rows: Any) -> None:
    with db.session_factory() as session, session.begin():
        for row in rows:
            session.merge(row)


def _one(api: TestClient, territory_id: str, service_id: str, **params: str) -> dict[str, Any]:
    response = api.get(f"{ROOT}/territories/{territory_id}/services/{service_id}/coverage-intelligence",
                       headers=OPS, params=params)
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


def _list(api: TestClient, path: str = "/coverage-intelligence", **params: str) -> list[dict[str, Any]]:
    response = api.get(f"{ROOT}{path}", headers=OPS, params=params)
    assert response.status_code == 200, response.text
    return response.json()["items"]  # type: ignore[no-any-return]


def _counts(body: dict[str, Any]) -> tuple[tuple[int, int, int], ...]:
    return tuple((body[k]["workers"], body[k]["employees"], body[k]["vendors"])
                 for k in ("structural", "eligible", "currently_dispatchable"))


# --- Status derivation -----------------------------------------------------------------------


def test_no_active_workforce_in_territory(api: TestClient, seeded_database: Database) -> None:
    body = _one(api, EMP, "cleaning")
    assert (body["status"], body["workforce_coverage"]) == ("NO_TERRITORY_WORKFORCE", None)
    assert _counts(body) == ((0, 0, 0), (0, 0, 0), (0, 0, 0))
    assert body["reasons"] == ["No active workforce covers this territory."]
    _assign(api, EMP, N1)
    with seeded_database.session_factory() as session, session.begin():
        session.get(Worker, N1).active = False  # type: ignore[union-attr]
    body = _one(api, EMP, "cleaning")
    assert body["status"] == "NO_TERRITORY_WORKFORCE"
    assert body["reason_counts"]["worker_inactive"] == 1
    assert "1 assigned worker(s) are inactive." in body["reasons"]


def test_workforce_without_service_skill(api: TestClient) -> None:
    _assign(api, GAJ, N1)
    body = _one(api, GAJ, "plumbing")
    assert body["status"] == "NO_SERVICE_SKILL"
    assert _counts(body) == ((1, 1, 0), (0, 0, 0), (0, 0, 0))
    assert body["reason_counts"] == {"not_eligible": 1}
    assert body["reasons"][0] == "Active workforce covers this territory, but none has an active Plumbing skill."


def test_inactive_skill_is_no_service_skill(api: TestClient, seeded_database: Database) -> None:
    _assign(api, MDW, E1)
    with seeded_database.session_factory() as session, session.begin():
        session.get(WorkerSkill, f"s-{E1}").status = "inactive"  # type: ignore[union-attr]
    body = _one(api, MDW, "cleaning")
    assert (body["status"], body["reason_counts"]) == ("NO_SERVICE_SKILL", {"skill_inactive": 1})


def test_skill_without_approved_qualification(api: TestClient) -> None:
    _assign(api, GAJ, N1, T1)
    body = _one(api, GAJ, "plumbing")
    assert body["status"] == "TRAINING_OR_QUALIFICATION_GAP"
    assert body["reason_counts"] == {"not_eligible": 1, "training_required": 1}
    assert body["workforce"][VENDOR]["status"] == "TRAINING_OR_QUALIFICATION_GAP"
    assert body["workforce"][EMPLOYEE]["status"] == "NO_SERVICE_SKILL"
    assert "Vendor coverage exists but its Plumbing qualification is not approved." in body["reasons"]


def test_qualified_but_unavailable_is_structural_only(api: TestClient, seeded_database: Database) -> None:
    """The spec example: an approved, assigned employee who is unavailable."""
    _assign(api, MDW, E1)
    _set(seeded_database, WorkerAvailability(worker_id=E1, status="unavailable"))
    body = _one(api, MDW, "cleaning")
    assert (body["territory_name"], body["status"]) == ("Madhurawada", "STRUCTURAL_COVERAGE_ONLY")
    assert _counts(body) == ((1, 1, 0), (1, 1, 0), (0, 0, 0))
    assert body["reason_counts"] == {"unavailable": 1}
    assert body["reasons"] == [
        "1 qualified worker(s) cover Cleaning here, but none is currently dispatchable.",
        "1 assigned worker(s) are unavailable or on break.",
        "Employee coverage exists but no employee worker is currently dispatchable."]


def test_qualified_but_at_capacity_is_structural_only(api: TestClient, seeded_database: Database) -> None:
    _assign(api, MDW, E1)
    _set(seeded_database, WorkerCapacity(worker_id=E1, max_capacity=1),
         WorkerAvailability(worker_id="w-1001", status="unavailable"),
         WorkerAvailability(worker_id=V1, status="unavailable"))
    # E1 takes job-1005 (no territory): the live offer fills E1's capacity.
    offer = api.post("/api/v1/dev/dispatch/jobs/job-1005/offer", headers=OPS, json={"valid_for_minutes": 30})
    assert offer.json()["offer"]["worker_id"] == E1
    body = _one(api, MDW, "cleaning")
    assert (body["status"], body["reason_counts"]) == ("STRUCTURAL_COVERAGE_ONLY", {"at_capacity": 1})
    assert "1 assigned worker(s) are at capacity." in body["reasons"]


def test_currently_dispatchable(api: TestClient) -> None:
    _assign(api, MDW, E1)
    body = _one(api, MDW, "cleaning")
    assert (body["status"], body["reason_counts"]) == ("CURRENTLY_DISPATCHABLE", {})
    assert _counts(body) == ((1, 1, 0), (1, 1, 0), (1, 1, 0))
    assert body["reasons"] == ["1 worker(s) are currently dispatchable for Cleaning."]


# --- Workforce sources -----------------------------------------------------------------------


def test_employee_only_coverage(api: TestClient) -> None:
    _assign(api, MDW, E1)
    assert _one(api, MDW, "cleaning")["workforce_coverage"] == "EMPLOYEE_ONLY_COVERAGE"


def test_vendor_only_coverage(api: TestClient) -> None:
    _assign(api, MDW, V1)
    body = _one(api, MDW, "cleaning")
    assert (body["workforce_coverage"], _counts(body)[1]) == ("VENDOR_ONLY_COVERAGE", (1, 0, 1))


def test_both_sources_with_one_not_dispatchable(api: TestClient, seeded_database: Database) -> None:
    _assign(api, MDW, E1, V1)
    _set(seeded_database, WorkerAvailability(worker_id=E1, status="on_break"))
    body = _one(api, MDW, "cleaning")
    assert (body["status"], body["workforce_coverage"]) == ("CURRENTLY_DISPATCHABLE", "BOTH_WORKFORCE_SOURCES_COVERED")
    assert {t: s["status"] for t, s in body["workforce"].items()} == {
        EMPLOYEE: "STRUCTURAL_COVERAGE_ONLY", VENDOR: "CURRENTLY_DISPATCHABLE"}
    assert "Employee coverage exists but no employee worker is currently dispatchable." in body["reasons"]


# --- Filters -----------------------------------------------------------------------------------


def test_workforce_type_filter(api: TestClient, seeded_database: Database) -> None:
    _assign(api, MDW, E1, V1)
    _set(seeded_database, WorkerAvailability(worker_id=E1, status="unavailable"))
    body = _one(api, MDW, "cleaning", workforce_type=EMPLOYEE)
    assert body["status"] == "STRUCTURAL_COVERAGE_ONLY"
    assert _counts(body) == ((1, 1, 0), (1, 1, 0), (0, 0, 0))
    assert list(body["workforce"]) == [EMPLOYEE]
    assert body["workforce_coverage"] == "BOTH_WORKFORCE_SOURCES_COVERED"  # a fact about the territory
    assert body["reasons"][0] == "1 qualified worker(s) cover Cleaning here, but none is currently dispatchable."
    vendors = _one(api, MDW, "cleaning", workforce_type=VENDOR)
    assert (vendors["status"], _counts(vendors)[2]) == ("CURRENTLY_DISPATCHABLE", (1, 0, 1))
    assert api.get(f"{ROOT}/coverage-intelligence", headers=OPS, params={"workforce_type": "vendor"}).status_code == 422


def test_territory_filter(api: TestClient) -> None:
    items = _list(api, territory_id=MDW)
    assert {(i["territory_id"], i["service_id"]) for i in items} == {(MDW, s) for s in SERVICES}
    assert _list(api, f"/territories/{MDW}/coverage-intelligence") == items
    assert api.get(f"{ROOT}/coverage-intelligence", headers=OPS, params={"territory_id": "t-none"}).status_code == 404
    assert api.get(f"{ROOT}/territories/t-none/coverage-intelligence", headers=OPS).status_code == 404


def test_service_filter(api: TestClient) -> None:
    items = _list(api, service_id="plumbing")
    assert sorted((i["territory_id"], i["service_id"]) for i in items) == [
        (EMP, "plumbing"), (GAJ, "plumbing"), (MDW, "plumbing")]
    assert api.get(f"{ROOT}/coverage-intelligence", headers=OPS, params={"service_id": "gardening"}).status_code == 404
    assert api.get(f"{ROOT}/territories/{MDW}/services/gardening/coverage-intelligence",
                   headers=OPS).status_code == 404


def test_status_filter_matches_either_label(api: TestClient) -> None:
    _assign(api, MDW, E1, V1)
    _assign(api, GAJ, N1)
    assert [(i["territory_id"], i["service_id"]) for i in _list(api, status="BOTH_WORKFORCE_SOURCES_COVERED")] == [
        (MDW, "cleaning")]
    assert {i["territory_id"] for i in _list(api, status="NO_SERVICE_SKILL")} == {GAJ, MDW}
    assert {i["status"] for i in _list(api, status="NO_TERRITORY_WORKFORCE")} == {"NO_TERRITORY_WORKFORCE"}
    assert api.get(f"{ROOT}/coverage-intelligence", headers=OPS, params={"status": "weak"}).status_code == 422


def test_list_puts_the_deepest_gap_first(api: TestClient) -> None:
    _assign(api, MDW, E1)
    _assign(api, GAJ, T1)
    items = [(i["status"], i["territory_code"], i["service_id"]) for i in _list(api)]
    statuses = [s for s, _, _ in items]
    order = ["NO_TERRITORY_WORKFORCE", "NO_SERVICE_SKILL", "TRAINING_OR_QUALIFICATION_GAP",
             "STRUCTURAL_COVERAGE_ONLY", "CURRENTLY_DISPATCHABLE"]
    assert statuses == sorted(statuses, key=order.index)
    assert items[0] == ("NO_TERRITORY_WORKFORCE", "EMP", "cleaning")
    assert items[-1] == ("CURRENTLY_DISPATCHABLE", "MDW", "cleaning")
    assert len(items) == 3 * len(SERVICES)


def test_inactive_territory_is_listed_only_on_request(api: TestClient) -> None:
    _assign(api, MDW, E1)
    api.put(f"{ROOT}/territories/{MDW}", headers=OPS, json={"active": False})
    assert MDW not in {i["territory_id"] for i in _list(api)}
    body = _one(api, MDW, "cleaning")
    assert (body["territory_active"], body["status"]) == (False, "NO_TERRITORY_WORKFORCE")


# --- Explanatory, read-only, operations-only ----------------------------------------------------


def test_explanations_never_prescribe(api: TestClient, seeded_database: Database) -> None:
    _assign(api, MDW, E1, V1, N1)
    _assign(api, GAJ, T1)
    _set(seeded_database, WorkerAvailability(worker_id=E1, status="unavailable"))
    for item in _list(api):
        for line in item["reasons"]:
            lowered = line.lower()
            assert not any(word in lowered for word in ("should", "reassign", "assign employee", "assign vendor",
                                                        "offer", "ranking", "prefer")), line


@pytest.mark.parametrize("token", ["dev:w-e1:employee", "dev:w-v1:vendor_worker", "dev-customer:job-1005",
                                   "dev-quality:qa-1"])
def test_only_operations_can_read_intelligence(api: TestClient, token: str) -> None:
    for path in ("/coverage-intelligence", f"/territories/{MDW}/coverage-intelligence",
                 f"/territories/{MDW}/services/cleaning/coverage-intelligence"):
        assert api.get(f"{ROOT}{path}", headers=bearer(token)).status_code == 403, path
        assert api.get(f"{ROOT}{path}").status_code == 401, path


def test_intelligence_changes_nothing_and_leaves_dispatch_alone(api: TestClient, seeded_database: Database) -> None:
    _assign(api, MDW, E1, V1)
    assert api.put(f"{ROOT}/jobs/job-1005/territory", headers=OPS, json={"territory_id": MDW}).status_code == 200
    preview = api.post("/api/v1/dev/dispatch/jobs/job-1005/preview", headers=OPS).json()["candidates"]
    tables = ["workers", "service_territories", "worker_service_territories", "jobs", "job_offers", "job_events",
              "worker_availability", "worker_capacity", "worker_skills", "worker_qualifications"]

    def snapshot() -> dict[str, list[Any]]:
        with seeded_database.engine.connect() as connection:
            return {t: [tuple(r) for r in connection.execute(text(f"SELECT * FROM {t} ORDER BY 1"))] for t in tables}

    before = snapshot()
    for params in ({}, {"workforce_type": EMPLOYEE}, {"status": "CURRENTLY_DISPATCHABLE"}):
        _list(api, **params)
        _list(api, f"/territories/{MDW}/coverage-intelligence", **params)
    _one(api, MDW, "cleaning")
    assert snapshot() == before
    assert api.post("/api/v1/dev/dispatch/jobs/job-1005/preview", headers=OPS).json()["candidates"] == preview
