"""Owner-approved Operations workforce reads: the worker list, one worker's
setup in one read, territories including inactive ones, and the Operations
catalog. Read-only; Operations only (dev auth here, Entra staff in
production â€” see the production section at the end)."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.auth.identity import WorkforceType
from app.availability.models import AvailabilityStatus, WorkerAvailability
from app.availability.service import MAX_CAPACITY_LIMIT
from app.core.clock import get_now
from app.db.base import Base
from app.db.session import Database
from app.eligibility.catalog import SERVICES
from app.eligibility.models import SkillLevel, SkillStatus, TrainingStatus
from app.training.catalog import COURSES
from app.workers.models import Worker
from tests.conftest import EMPLOYEE, VENDOR, bearer

OPS = bearer("dev-operations:ops-1")
QUALITY = bearer("dev-quality:qa-1")
ROOT = "/api/v1/dev/operations"
WORKERS = f"{ROOT}/workers"
CATALOG = f"{ROOT}/catalog"
TERRITORIES = f"{ROOT}/territories"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clock(api: TestClient) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]


def _add_worker(db: Database, worker_id: str, name: str, *, active: bool = True,
                workforce_type: str = "employee") -> None:
    with db.session_factory() as session, session.begin():
        session.add(Worker(id=worker_id, workforce_type=workforce_type, name=name, phone=f"p-{worker_id}",
                           service_category="Plumbing", active=active))


# --- Authorization --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [WORKERS, f"{WORKERS}/w-1001", CATALOG, f"{TERRITORIES}?include_inactive=true"])
@pytest.mark.parametrize("headers", [VENDOR, EMPLOYEE, QUALITY, bearer("dev-customer:c-1"), {}])
def test_only_operations_may_read(api: TestClient, path: str, headers: dict[str, str]) -> None:
    response = api.get(path, headers=headers)
    assert response.status_code in (401, 403), response.text
    assert "error" in response.json()


# --- Worker list ----------------------------------------------------------------------------------------------

def test_worker_list_shape_and_no_phone_or_uid(api: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        worker = session.get(Worker, "w-2002")
        worker.auth_provider, worker.auth_subject = "firebase", "uid-secret-2002"
        session.get(WorkerAvailability, "w-2002").status = "on_break"
    response = api.get(WORKERS, headers=OPS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "items": [
            {"id": "w-1001", "name": "Ravi Kumar", "workforce_type": "vendor_worker", "service_category": "Cleaning",
             "active": True, "availability_status": "available", "identity_linked": False},
            {"id": "w-2002", "name": "Anita Sharma", "workforce_type": "employee", "service_category": "Electrical",
             "active": True, "availability_status": "on_break", "identity_linked": True},
        ],
        "limit": 50, "offset": 0, "total": 2, "has_more": False,
    }
    assert "9876543210" not in response.text and "uid-secret-2002" not in response.text


def test_worker_list_without_availability_reads_null(api: TestClient, seeded_database: Database) -> None:
    _add_worker(seeded_database, "w-3003", "New Hire")
    item = api.get(WORKERS, headers=OPS, params={"q": "w-3003"}).json()["items"][0]
    assert item["availability_status"] is None


def test_worker_list_filters(api: TestClient, seeded_database: Database) -> None:
    _add_worker(seeded_database, "w-3003", "Old Timer", active=False)
    _add_worker(seeded_database, "w-4004", "Ravindra 100%_x")

    def ids(**params: Any) -> list[str]:
        response = api.get(WORKERS, headers=OPS, params=params)
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()["items"]]

    assert ids() == ["w-1001", "w-2002", "w-3003", "w-4004"]
    assert ids(active="true") == ["w-1001", "w-2002", "w-4004"]
    assert ids(active="false") == ["w-3003"]
    assert ids(q="RAVI") == ["w-1001", "w-4004"]  # name, case-insensitive
    assert ids(q="2002") == ["w-2002"]  # id
    assert ids(q="100%_") == ["w-4004"]  # LIKE wildcards are literal
    assert ids(q="%") == ["w-4004"]
    assert ids(q="9876543210") == []  # the phone number is never searched
    assert ids(q="ravi", active="false") == []


def test_worker_list_pagination_and_bounds(api: TestClient, seeded_database: Database) -> None:
    for n in range(3, 8):
        _add_worker(seeded_database, f"w-{n}00{n}", f"Worker {n}")
    page = api.get(WORKERS, headers=OPS, params={"limit": 3, "offset": 0}).json()
    assert (len(page["items"]), page["total"], page["has_more"]) == (3, 7, True)
    last = api.get(WORKERS, headers=OPS, params={"limit": 3, "offset": 6}).json()
    assert ([i["id"] for i in last["items"]], last["has_more"]) == (["w-7007"], False)
    assert api.get(WORKERS, headers=OPS, params={"limit": 100}).status_code == 200
    for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"active": "maybe"}, {"q": ""},
                   {"q": "x" * 201}):
        response = api.get(WORKERS, headers=OPS, params=params)
        assert response.status_code == 422, params
        assert response.json()["error"]["code"] == "validation"


# --- One worker -----------------------------------------------------------------------------------------------

def test_worker_detail_aggregates_the_worker_route_representations(api: TestClient) -> None:
    assert api.put(f"{TERRITORIES}/t-north", headers=OPS, json={"name": "North", "code": "N"}).status_code == 200
    assert api.put(f"{WORKERS}/w-1001/territories/t-north", headers=OPS, json={"active": True}).status_code == 200
    response = api.get(f"{WORKERS}/w-1001", headers=OPS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"worker", "availability", "capacity", "skills", "qualifications", "training",
                         "territories"}
    assert body["worker"] == {"id": "w-1001", "name": "Ravi Kumar", "workforce_type": "vendor_worker",
                              "service_category": "Cleaning", "active": True, "availability_status": "available",
                              "identity_linked": False}
    # Exactly what the worker reads about themselves.
    for part, path in (("availability", "availability"), ("capacity", "capacity")):
        assert body[part] == api.get(f"/api/v1/worker/{path}", headers=VENDOR).json()
    assert body["skills"] == api.get("/api/v1/worker/skills", headers=VENDOR).json()["items"]
    assert body["qualifications"] == api.get("/api/v1/worker/qualifications", headers=VENDOR).json()["items"]
    assert body["training"] == api.get("/api/v1/worker/training", headers=VENDOR).json()["items"]
    assert body["territories"] == api.get("/api/v1/worker/territories", headers=VENDOR).json()["items"]
    assert [s["service_id"] for s in body["skills"]] == ["ac servicing", "cleaning"]
    assert body["capacity"]["max_capacity"] == 3
    assert [t["course_id"] for t in body["training"]] == ["course-electrical-safety"]
    assert [(t["territory_id"], t["active"]) for t in body["territories"]] == [("t-north", True)]
    assert "9876543210" not in response.text


def test_worker_detail_of_an_inactive_worker_with_no_records(api: TestClient, seeded_database: Database) -> None:
    _add_worker(seeded_database, "w-3003", "Old Timer", active=False)
    body = api.get(f"{WORKERS}/w-3003", headers=OPS).json()
    assert body["worker"]["active"] is False
    assert body["availability"]["status"] is None and body["capacity"]["max_capacity"] is None
    assert body["capacity"]["has_capacity"] is False
    assert body["skills"] == body["qualifications"] == body["training"] == body["territories"] == []


def test_unknown_worker_is_404(api: TestClient) -> None:
    response = api.get(f"{WORKERS}/w-missing", headers=OPS)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.json()["error"]["message"] == "Worker not found."


# --- Territories including inactive ---------------------------------------------------------------------------

def test_territory_list_include_inactive(api: TestClient) -> None:
    for territory_id, code, active in (("t-b", "B", True), ("t-a", "A", False), ("t-c", "C", True)):
        assert api.put(f"{TERRITORIES}/{territory_id}", headers=OPS,
                       json={"name": territory_id, "code": code, "active": active}).status_code == 200
    assert api.put(f"{WORKERS}/w-1001/territories/t-a", headers=OPS, json={"active": True}).status_code == 200
    default = api.get(TERRITORIES, headers=OPS).json()["items"]
    assert [t["territory_id"] for t in default] == ["t-b", "t-c"]  # unchanged: active only
    assert api.get(TERRITORIES, headers=OPS, params={"include_inactive": "false"}).json()["items"] == default
    everything = api.get(TERRITORIES, headers=OPS, params={"include_inactive": "true"}).json()["items"]
    assert [(t["territory_id"], t["active"]) for t in everything] == [("t-a", False), ("t-b", True), ("t-c", True)]
    inactive = everything[0]
    # An inactive territory never covers anything, even with an active assignment.
    assert (inactive["worker_count"], inactive["services"]) == (0, [])
    assert sorted(inactive["missing_services"]) == sorted(SERVICES)
    filtered = api.get(TERRITORIES, headers=OPS, params={"include_inactive": "true", "workforce_type": "employee"})
    assert [t["territory_id"] for t in filtered.json()["items"]] == ["t-a", "t-b", "t-c"]
    assert api.get(TERRITORIES, headers=OPS, params={"include_inactive": "maybe"}).status_code == 422


# --- Catalog --------------------------------------------------------------------------------------------------

def test_catalog_is_read_from_the_backend_modules(api: TestClient) -> None:
    response = api.get(CATALOG, headers=OPS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "services": [{"id": service_id, "name": name} for service_id, name in SERVICES.items()],
        "courses": [{"id": course_id, "service_id": c.service_id, "required": c.required}
                    for course_id, c in COURSES.items()],
        "skill_levels": [v.value for v in SkillLevel],
        "skill_statuses": [v.value for v in SkillStatus],
        "training_statuses": [v.value for v in TrainingStatus],
        "availability_statuses": [v.value for v in AvailabilityStatus],
        "workforce_types": [v.value for v in WorkforceType],
        "max_capacity_limit": MAX_CAPACITY_LIMIT,
    }
    # Package-only services are not eligibility services.
    assert "bathroom cleaning" not in [s["id"] for s in body["services"]]
    assert all(c["service_id"] in SERVICES for c in body["courses"])


# --- Production (Entra staff) ---------------------------------------------------------------------------------

@pytest.fixture
def production(tmp_path: Path) -> Iterator[TestClient]:
    from app.dev.seed import seed
    from tests.production_auth import production_app, seed_staff

    db = Database(f"sqlite:///{tmp_path / 'prod.db'}")
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        seed(session, now=NOW)
    seed_staff(db)
    with production_app(db, now=lambda: NOW) as client:
        yield client
    db.dispose()


def test_production_routes_are_operations_staff_only(production: TestClient) -> None:
    from tests.production_auth import ops, quality

    api = "/api/v1/operations"
    paths = [f"{api}/workers", f"{api}/workers/w-1001", f"{api}/catalog", f"{api}/territories?include_inactive=true"]
    for path in paths:
        assert production.get(path, headers=ops()).status_code == 200, path
        assert production.get(path, headers=quality()).status_code == 403, path
        assert production.get(path, headers=OPS).status_code == 401, path  # dev tokens are not staff
        assert production.get(path).status_code == 401, path
    assert production.get(f"{api}/workers/w-missing", headers=ops()).status_code == 404
    assert production.get(f"/api/v1/dev/operations/workers", headers=ops()).status_code == 404
