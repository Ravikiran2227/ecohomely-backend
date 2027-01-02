"""Instant contract v1: INSTANT_AUTO_TERRITORY (off by default) — a new
customer job's territory derived from its pin through the M6 service area,
only when exactly one ACTIVE territory matches. Synthetic test data only
(`service_area_fixtures`)."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, update

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.db.session import Database
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.territories.models import ServiceTerritory
from tests.conftest import bearer, make_settings
from tests.service_area_fixtures import (
    INSIDE_A, INSIDE_B, ON_SHARED_EDGE_A_B, PIN_B, TERRITORY_A, TERRITORY_B, write_config,
)

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
OPS = bearer("dev-operations:ops-1")
JOBS = "/api/v1/customer/jobs"
LEGACY: dict[str, Any] = {
    "service_id": "cleaning", "package_name": "Deep Home Cleaning", "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240, "address": "SYNTHETIC TEST ADDRESS 77", "area": "Test Area",
    "latitude": INSIDE_A[0], "longitude": INSIDE_A[1],
}
PACKAGE: dict[str, Any] = {
    "service_id": "bathroom cleaning", "package_id": "bathroom-full-deep", "quantity": 1,
    "scheduled_at": "2030-01-02T10:00:00+05:30", "address": "SYNTHETIC TEST ADDRESS 77", "area": "Test Area",
    "latitude": INSIDE_B[0], "longitude": INSIDE_B[1],
}


@pytest.fixture(autouse=True)
def _territories(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add_all([ServiceTerritory(id="t-test-sa-a", name="TEST A (synthetic)", code=TERRITORY_A, active=True),
                         ServiceTerritory(id="t-test-sa-b", name="TEST B (synthetic)", code=TERRITORY_B, active=True)])


def _client(db: Database, folder: Path | None, edit: Callable[[dict[str, Any]], None] | None = None,
            **settings: Any) -> Iterator[TestClient]:
    if folder is not None:
        settings = {"service_area_enforcement_enabled": True,
                    "service_area_config_path": str(write_config(folder, edit_config=edit)), **settings}
    app = create_app(make_settings(**settings), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def auto(seeded_database: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from _client(seeded_database, tmp_path, instant_auto_territory=True,
                       bathroom_cleaning_customer_enabled=True)


@pytest.fixture
def enforced_only(seeded_database: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from _client(seeded_database, tmp_path, bathroom_cleaning_customer_enabled=True)


def _post(client: TestClient, body: dict[str, Any], key: str = "auto-terr-0001") -> Any:
    return client.post(JOBS, headers={**CUSTOMER, "Idempotency-Key": key}, json=body)


def _job(db: Database, job_id: str) -> tuple[Job, list[JobEvent]]:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        events = list(session.scalars(select(JobEvent).where(JobEvent.job_id == job_id)))
        session.expunge_all()
        assert job is not None
        return job, events


def _at(body: dict[str, Any], point: tuple[float, float]) -> dict[str, Any]:
    return {**body, "latitude": point[0], "longitude": point[1]}


# --- Settings --------------------------------------------------------------------------------------------


def test_the_flag_defaults_to_off() -> None:
    assert make_settings().instant_auto_territory is False


def test_the_flag_needs_the_service_area() -> None:
    with pytest.raises(ValidationError, match="SERVICE_AREA_ENFORCEMENT_ENABLED"):
        make_settings(instant_auto_territory=True)


# --- Off: unchanged ----------------------------------------------------------------------------------------


def test_flag_off_leaves_the_territory_unset(enforced_only: TestClient, seeded_database: Database) -> None:
    response = _post(enforced_only, LEGACY)
    assert response.status_code == 201
    job, events = _job(seeded_database, response.json()["id"])
    assert job.territory_id is None
    assert [(e.event_type, e.details) for e in events] == [("requested", None)]


def test_flag_off_response_is_unchanged(enforced_only: TestClient, auto: TestClient) -> None:
    off = _post(enforced_only, LEGACY, key="auto-terr-off-01").json()
    on = _post(auto, LEGACY, key="auto-terr-on-001").json()
    assert set(off) == set(on)  # territory is Operations-only: never in the customer payload
    assert "territory_id" not in on


# --- On ----------------------------------------------------------------------------------------------------


def test_a_single_matching_territory_is_assigned_and_audited(auto: TestClient, seeded_database: Database) -> None:
    response = _post(auto, LEGACY)
    assert response.status_code == 201
    job, events = _job(seeded_database, response.json()["id"])
    assert (job.status, job.territory_id) == ("requested", "t-test-sa-a")
    assert [(e.event_type, e.details) for e in events] == [
        ("requested", {"territory_id": "t-test-sa-a", "territory_source": "service_area"})]


def test_package_bookings_are_assigned_too(auto: TestClient, seeded_database: Database) -> None:
    response = _post(auto, PACKAGE)
    assert response.status_code == 201, response.text
    assert _job(seeded_database, response.json()["id"])[0].territory_id == "t-test-sa-b"


def test_two_matching_territories_leave_it_for_operations(auto: TestClient, seeded_database: Database) -> None:
    response = _post(auto, _at(LEGACY, ON_SHARED_EDGE_A_B))
    assert response.status_code == 201
    job, events = _job(seeded_database, response.json()["id"])
    assert job.territory_id is None
    assert events[0].details is None


def test_an_inactive_second_territory_still_leaves_exactly_one(auto: TestClient, seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.execute(update(ServiceTerritory).where(ServiceTerritory.code == TERRITORY_B).values(active=False))
    response = _post(auto, _at(LEGACY, ON_SHARED_EDGE_A_B))
    assert response.status_code == 201
    assert _job(seeded_database, response.json()["id"])[0].territory_id == "t-test-sa-a"


def test_two_pincodes_of_the_same_territory_are_one_match(seeded_database: Database, tmp_path: Path) -> None:
    def same_territory(document: dict[str, Any]) -> None:
        for item in document["pincodes"]:
            if item["pincode"] == PIN_B:
                item["territory_code"] = TERRITORY_A

    for client in _client(seeded_database, tmp_path, same_territory, instant_auto_territory=True):
        response = _post(client, _at(LEGACY, ON_SHARED_EDGE_A_B))
        assert response.status_code == 201
        assert _job(seeded_database, response.json()["id"])[0].territory_id == "t-test-sa-a"


def test_a_replay_is_unchanged(auto: TestClient, seeded_database: Database) -> None:
    first = _post(auto, LEGACY)
    replay = _post(auto, LEGACY)
    assert (first.status_code, replay.status_code) == (201, 200)
    assert replay.json() == first.json()
    assert len(_job(seeded_database, first.json()["id"])[1]) == 1


def test_an_assigned_job_validates_without_an_operations_territory_step(auto: TestClient) -> None:
    job_id = _post(auto, LEGACY).json()["id"]
    response = auto.post(f"/api/v1/dev/operations/jobs/{job_id}/validate", headers=OPS)
    assert response.status_code == 200, response.text
    # Operations can still change it before the job is offered (the same path as before).
    assert auto.put(f"/api/v1/dev/operations/jobs/{job_id}/territory", headers=OPS,
                    json={"territory_id": "t-test-sa-b"}).status_code == 200


# --- INSTANT_TERRITORY_FROM_PINCODE: no boundary data, the territory comes from the booking's pincode --------

PINCODE = "530017"


def _pincode_territory(db: Database, active: bool = True) -> None:
    with db.session_factory() as session, session.begin():
        session.add(ServiceTerritory(id="t-test-pin", name="TEST PIN (synthetic)", code=f"T-{PINCODE}", active=active))


@pytest.fixture
def by_pincode(seeded_database: Database) -> Iterator[TestClient]:
    yield from _client(seeded_database, None, instant_territory_from_pincode=True,
                       bathroom_cleaning_customer_enabled=True)


@pytest.mark.parametrize("body", [LEGACY, PACKAGE], ids=["legacy", "package"])
def test_pincode_sets_the_territory(by_pincode: TestClient, seeded_database: Database, body: dict[str, Any]) -> None:
    _pincode_territory(seeded_database)
    response = _post(by_pincode, {**body, "pincode": PINCODE})
    assert response.status_code == 201, response.text
    job, events = _job(seeded_database, response.json()["id"])
    assert job.territory_id == "t-test-pin"
    assert events[0].details == {"territory_id": "t-test-pin", "territory_source": "pincode"}


@pytest.mark.parametrize(("pincode", "active"), [(None, True), ("530099", True), (PINCODE, False)],
                         ids=["no-pincode", "no-territory", "inactive"])
def test_pincode_without_an_active_territory_stays_unset(
    by_pincode: TestClient, seeded_database: Database, pincode: str | None, active: bool,
) -> None:
    _pincode_territory(seeded_database, active)
    response = _post(by_pincode, {**LEGACY, **({"pincode": pincode} if pincode else {})})
    assert response.status_code == 201, response.text
    assert _job(seeded_database, response.json()["id"])[0].territory_id is None


def test_the_pincode_flag_defaults_to_off(enforced_only: TestClient) -> None:
    assert make_settings().instant_territory_from_pincode is False
