"""M6: the service-area check on customer booking creation.

Off (default): unchanged — any valid location is booked. On: a NEW booking
must fall inside an ENABLED pincode whose territory exists and is active;
anything else is one 422 `area_not_serviceable` and nothing is written.
Replays and every existing error are unchanged. Synthetic test data only
(`service_area_fixtures`): none of it is a real place or pincode."""

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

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
    IN_HOLE_OF_A, INSIDE_A, INSIDE_B, INSIDE_B_SECOND_PIECE, INSIDE_DISABLED, ON_SHARED_EDGE_A_B, OUTSIDE_ALL,
    PIN_A, TERRITORY_A, TERRITORY_B, disable, write_config,
)

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
JOBS = "/api/v1/customer/jobs"
DEV_JOBS = "/api/v1/dev/customer/jobs"
ADDRESS = "SYNTHETIC TEST ADDRESS 77"
LEGACY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240,
    "address": ADDRESS,
    "area": "Test Area",
    "latitude": INSIDE_A[0],
    "longitude": INSIDE_A[1],
}
PACKAGE: dict[str, Any] = {
    "service_id": "bathroom cleaning",
    "package_id": "bathroom-full-deep",
    "quantity": 1,
    "scheduled_at": "2030-01-02T10:00:00+05:30",
    "address": ADDRESS,
    "area": "Test Area",
    "latitude": INSIDE_A[0],
    "longitude": INSIDE_A[1],
}


def _at(body: dict[str, Any], point: tuple[float, float]) -> dict[str, Any]:
    return {**body, "latitude": point[0], "longitude": point[1]}


@pytest.fixture(autouse=True)
def _territories(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add_all([ServiceTerritory(id="t-test-sa-a", name="TEST A (synthetic)", code=TERRITORY_A, active=True),
                         ServiceTerritory(id="t-test-sa-b", name="TEST B (synthetic)", code=TERRITORY_B, active=True)])


def _client(db: Database, **settings: Any) -> Iterator[TestClient]:
    app = create_app(make_settings(**settings), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _enforced(db: Database, folder: Path, edit: Callable[[dict[str, Any]], None] | None = None,
              **settings: Any) -> Iterator[TestClient]:
    path = write_config(folder, edit_config=edit)
    yield from _client(db, service_area_enforcement_enabled=True, service_area_config_path=str(path), **settings)


@pytest.fixture
def off(seeded_database: Database) -> Iterator[TestClient]:
    yield from _client(seeded_database)


@pytest.fixture
def on(seeded_database: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from _enforced(seeded_database, tmp_path)


@pytest.fixture
def on_with_packages(seeded_database: Database, tmp_path: Path) -> Iterator[TestClient]:
    yield from _enforced(seeded_database, tmp_path, bathroom_cleaning_customer_enabled=True)


def _post(client: TestClient, body: dict[str, Any], key: str = "sa-booking-0001", url: str = JOBS) -> Any:
    return client.post(url, headers={**CUSTOMER, "Idempotency-Key": key}, json=body)


def _counts(db: Database) -> tuple[int, int]:
    with db.session_factory() as session:
        return (session.scalar(select(func.count()).select_from(Job)) or 0,
                session.scalar(select(func.count()).select_from(JobEvent)) or 0)


def _assert_not_serviceable(response: Any) -> None:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "validation"
    assert error["details"] == [{"loc": ["body", "location"],
                                 "msg": "This location is outside the enabled service area.",
                                 "type": "area_not_serviceable"}]


# --- Off: unchanged ---------------------------------------------------------------------------------


def test_off_books_any_valid_location(off: TestClient) -> None:
    for index, point in enumerate([OUTSIDE_ALL, INSIDE_DISABLED, IN_HOLE_OF_A, (12.9716, 77.6070)]):
        response = _post(off, _at(LEGACY, point), key=f"sa-off-{index:04d}")
        assert response.status_code == 201, response.text


# --- On: accepted ---------------------------------------------------------------------------------


@pytest.mark.parametrize("point", [INSIDE_A, INSIDE_B, INSIDE_B_SECOND_PIECE, ON_SHARED_EDGE_A_B])
def test_on_accepts_a_pin_in_an_enabled_pincode(on: TestClient, seeded_database: Database,
                                                point: tuple[float, float]) -> None:
    response = _post(on, _at(LEGACY, point))
    assert response.status_code == 201, response.text
    with seeded_database.session_factory() as session:
        job = session.get(Job, response.json()["id"])
        assert job is not None
        assert job.territory_id is None  # Operations still assigns it (unchanged)
        assert (job.latitude, job.longitude) == point


def test_on_package_booking_is_checked_too(on_with_packages: TestClient, seeded_database: Database) -> None:
    assert _post(on_with_packages, PACKAGE, key="sa-pkg-0001").status_code == 201
    before = _counts(seeded_database)
    _assert_not_serviceable(_post(on_with_packages, _at(PACKAGE, OUTSIDE_ALL), key="sa-pkg-0002"))
    assert _counts(seeded_database) == before


# --- On: rejected ---------------------------------------------------------------------------------


@pytest.mark.parametrize("point", [OUTSIDE_ALL, INSIDE_DISABLED, IN_HOLE_OF_A,
                                   (INSIDE_B[1], INSIDE_B[0])])  # latitude/longitude swapped
def test_on_rejects_a_pin_outside_enabled_pincodes(on: TestClient, seeded_database: Database,
                                                   point: tuple[float, float]) -> None:
    before = _counts(seeded_database)
    _assert_not_serviceable(_post(on, _at(LEGACY, point)))
    assert _counts(seeded_database) == before


@pytest.mark.parametrize("state", ["inactive", "missing"])
def test_on_rejects_when_the_territory_is_inactive_or_missing(
        on: TestClient, seeded_database: Database, caplog: pytest.LogCaptureFixture, state: str) -> None:
    with seeded_database.session_factory() as session, session.begin():
        if state == "inactive":
            session.execute(update(ServiceTerritory).where(ServiceTerritory.code == TERRITORY_A).values(active=False))
        else:
            session.execute(update(ServiceTerritory).where(ServiceTerritory.code == TERRITORY_A)
                            .values(code="TEST-RENAMED"))
    before = _counts(seeded_database)
    with caplog.at_level(logging.INFO, logger="app.service_area.check"):
        _assert_not_serviceable(_post(on, _at(LEGACY, INSIDE_A)))
    assert _counts(seeded_database) == before
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == [
        f"Service area: enabled pincode {PIN_A} rejected a booking: territory_{state}."]
    # The other enabled pincode is unaffected.
    assert _post(on, _at(LEGACY, INSIDE_B), key="sa-booking-0002").status_code == 201


def test_logs_never_carry_the_location_or_address(on: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        _assert_not_serviceable(_post(on, _at(LEGACY, (1.876543, 1.812345))))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Service area: booking rejected: outside_enabled_pincodes." in text
    for secret in ("1.876543", "1.812345", ADDRESS, "Test Area"):
        assert secret not in text


def test_dev_intake_route_is_checked_too(on: TestClient) -> None:
    assert _post(on, LEGACY, key="sa-dev-0001", url=DEV_JOBS).status_code == 201
    _assert_not_serviceable(_post(on, _at(LEGACY, OUTSIDE_ALL), key="sa-dev-0002", url=DEV_JOBS))


# --- Existing behaviour first ---------------------------------------------------------------------


def test_existing_errors_come_before_the_area_check(on: TestClient) -> None:
    too_soon = _at({**LEGACY, "scheduled_at": "2030-01-01T11:45:00+05:30"}, OUTSIDE_ALL)
    response = _post(on, too_soon)
    assert response.status_code == 422
    assert [d["type"] for d in response.json()["error"]["details"]] == ["schedule_too_soon"]
    unknown = _at({**LEGACY, "service_id": "no-such-service"}, OUTSIDE_ALL)
    assert [d["type"] for d in _post(on, unknown, key="sa-booking-0002").json()["error"]["details"]] == [
        "service_unknown"]
    schema = {**_at(LEGACY, OUTSIDE_ALL), "latitude": 95}  # request schema errors are unchanged too
    details = _post(on, schema, key="sa-booking-0003").json()["error"]["details"]
    assert [d["loc"] for d in details] == [["body", "latitude"]]
    assert "area_not_serviceable" not in [d["type"] for d in details]


def test_replay_returns_the_original_job_after_the_area_changes(seeded_database: Database, tmp_path: Path) -> None:
    clients = _enforced(seeded_database, tmp_path / "before")
    client = next(clients)
    created = _post(client, LEGACY)
    assert created.status_code == 201
    clients.close()

    clients = _enforced(seeded_database, tmp_path / "after", edit=disable(PIN_A))
    client = next(clients)
    replay = _post(client, LEGACY)
    assert replay.status_code == 200
    assert replay.json()["id"] == created.json()["id"]
    _assert_not_serviceable(_post(client, LEGACY, key="sa-booking-0002"))  # a NEW booking there is refused
    clients.close()
