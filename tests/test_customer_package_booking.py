"""Phase 8B-1: Bathroom Cleaning packages in the customer catalog and booking
API, behind `bathroom_cleaning_customer_enabled` (off by default)."""

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.session import Database
from app.eligibility.catalog import SERVICES
from app.jobs.models import Job
from app.main import create_app
from app.packages import catalog
from tests.conftest import bearer, make_settings

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
CATALOG = "/api/v1/customer/catalog"
JOBS = "/api/v1/customer/jobs"
DEV_JOBS = "/api/v1/dev/customer/jobs"
KEY = "pkg-booking-0001"
PACKAGE: dict[str, Any] = {
    "service_id": "bathroom cleaning",
    "package_id": "bathroom-full-deep",
    "quantity": 1,
    "scheduled_at": "2030-01-02T10:00:00+05:30",  # tomorrow 10:00 IST
    "address": "22 Brigade Road",
    "area": "Ashok Nagar",
    "latitude": 12.9716,
    "longitude": 77.6070,
}
LEGACY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240,
    "address": "22 Brigade Road",
    "area": "Ashok Nagar",
    "latitude": 12.9716,
    "longitude": 77.6070,
}
LEGACY_FIELDS = {"id", "status", "service_category", "package_name", "instructions", "address", "area",
                 "latitude", "longitude", "scheduled_at", "estimated_duration_minutes", "created_at",
                 "updated_at"}


def _app(db: Database, enabled: bool) -> Iterator[TestClient]:
    app = create_app(make_settings(bathroom_cleaning_customer_enabled=enabled), database=db,
                     auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: NOW
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture(autouse=True)
def _customers(seeded_database: Database) -> None:
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


@pytest.fixture
def off(seeded_database: Database) -> Iterator[TestClient]:
    yield from _app(seeded_database, enabled=False)


@pytest.fixture
def on(seeded_database: Database) -> Iterator[TestClient]:
    yield from _app(seeded_database, enabled=True)


def _post(client: TestClient, body: Any, key: str | None = KEY, url: str = JOBS) -> Any:
    headers = {**CUSTOMER, **({"Idempotency-Key": key} if key is not None else {})}
    return client.post(url, headers=headers, json=body)


def _error(response: Any, status: int = 422) -> list[dict[str, Any]]:
    assert response.status_code == status, response.text
    return response.json()["error"]["details"]


def _customer_jobs(db: Database) -> list[Job]:
    with db.session_factory() as session:
        jobs = list(session.scalars(select(Job).where(Job.customer_id.is_not(None))).all())
        session.expunge_all()
        return jobs


def _deactivate(monkeypatch: pytest.MonkeyPatch, package_id: str) -> None:
    versions = tuple(dataclasses.replace(v, active=False) if v.package_id == package_id else v
                     for v in catalog.PACKAGE_VERSIONS)
    monkeypatch.setattr(catalog, "PACKAGE_VERSIONS", versions)


def test_the_flag_defaults_to_off() -> None:
    assert make_settings().bathroom_cleaning_customer_enabled is False


# --- Catalog --------------------------------------------------------------------------------------------


def test_flag_off_catalog_is_exactly_the_four_services(off: TestClient, api: TestClient) -> None:
    body = off.get(CATALOG, headers=CUSTOMER).json()
    assert "packages" not in body
    assert [s["id"] for s in body["services"]] == list(SERVICES)
    # Exactly the response of the default app.
    assert body == api.get(CATALOG, headers=CUSTOMER).json()


def test_flag_on_catalog_lists_bathroom_cleaning_and_its_packages(on: TestClient) -> None:
    body = on.get(CATALOG, headers=CUSTOMER).json()
    assert body["services"] == [
        *[{"id": service_id, "name": name} for service_id, name in SERVICES.items()],
        {"id": "bathroom cleaning", "name": "Bathroom Cleaning"},
    ]
    assert body["packages"] == [
        {"id": "bathroom-basic", "version": 1, "service_id": "bathroom cleaning",
         "name": "Basic Bathroom Cleaning", "first_unit_minutes": 60, "additional_unit_minutes": None,
         "maximum_quantity": 1},
        {"id": "bathroom-full-deep", "version": 1, "service_id": "bathroom cleaning",
         "name": "Full Deep Bathroom Cleaning", "first_unit_minutes": 120, "additional_unit_minutes": None,
         "maximum_quantity": 1},
        {"id": "bathroom-heavy-duty", "version": 1, "service_id": "bathroom cleaning",
         "name": "Heavy-Duty Bathroom Cleaning", "first_unit_minutes": 180, "additional_unit_minutes": None,
         "maximum_quantity": 1},
    ]


def test_the_catalog_exposes_no_internal_or_unapproved_package_data(on: TestClient) -> None:
    text = on.get(CATALOG, headers=CUSTOMER).text.lower()
    for word in ("active", "checklist", "price", "gst", "description", "inclusion", "exclusion",
                 "limitation", "photo"):
        assert word not in text, word


# --- Booking ----------------------------------------------------------------------------------------------


def test_flag_off_rejects_bathroom_cleaning_in_both_forms_and_on_both_routes(
        off: TestClient, seeded_database: Database) -> None:
    legacy_form = {**LEGACY, "service_id": "bathroom cleaning"}
    for url, body in ((JOBS, PACKAGE), (JOBS, legacy_form), (DEV_JOBS, legacy_form)):
        details = _error(_post(off, body, url=url))
        assert (details[0]["loc"], details[0]["type"]) == (["body", "service_id"], "service_unknown"), url
    assert _customer_jobs(seeded_database) == []


def test_flag_off_legacy_bookings_are_unchanged(off: TestClient) -> None:
    response = _post(off, LEGACY)
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == LEGACY_FIELDS
    assert (body["service_category"], body["package_name"], body["estimated_duration_minutes"]) == (
        "Cleaning", "Deep Home Cleaning", 240)


@pytest.mark.parametrize(("package_id", "minutes", "name"), [
    ("bathroom-basic", 60, "Basic Bathroom Cleaning"),
    ("bathroom-full-deep", 120, "Full Deep Bathroom Cleaning"),
    ("bathroom-heavy-duty", 180, "Heavy-Duty Bathroom Cleaning"),
])
def test_flag_on_package_booking_has_a_server_owned_duration(
        on: TestClient, seeded_database: Database, package_id: str, minutes: int, name: str) -> None:
    response = _post(on, {**PACKAGE, "package_id": package_id})
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == LEGACY_FIELDS | {"package_id", "package_version", "quantity"}
    assert (body["status"], body["service_category"], body["package_name"], body["estimated_duration_minutes"],
            body["package_id"], body["package_version"], body["quantity"]) == (
        "requested", "Bathroom Cleaning", name, minutes, package_id, 1, 1)
    (job,) = _customer_jobs(seeded_database)
    assert (job.package_id, job.package_version, job.quantity, job.estimated_duration_minutes,
            job.territory_id, job.assigned_worker_id) == (package_id, 1, 1, minutes, None, None)


def test_flag_on_legacy_form_for_a_package_service_is_package_required(
        on: TestClient, seeded_database: Database) -> None:
    for url in (JOBS, DEV_JOBS):
        details = _error(_post(on, {**LEGACY, "service_id": "Bathroom Cleaning"}, url=url))
        assert (details[0]["loc"], details[0]["type"]) == (["body", "package_id"], "package_required"), url
    assert _customer_jobs(seeded_database) == []


def test_flag_on_legacy_bookings_for_the_four_services_are_unchanged(on: TestClient) -> None:
    body = _post(on, LEGACY).json()
    assert set(body) == LEGACY_FIELDS
    assert body["estimated_duration_minutes"] == 240


@pytest.mark.parametrize(("changes", "loc", "kind"), [
    ({"package_id": "bathroom-nope"}, "package_id", "package_unknown"),
    ({"service_id": "cleaning"}, "service_id", "service_unknown"),  # the four services have no packages
    ({"service_id": "gardening"}, "service_id", "service_unknown"),
    ({"quantity": 2}, "quantity", "quantity_out_of_range"),
    ({"quantity": 0}, "quantity", "greater_than_equal"),
    ({"quantity": -1}, "quantity", "greater_than_equal"),
    ({"quantity": "1"}, "quantity", "int_type"),
    ({"quantity": 1.0}, "quantity", "int_type"),
    ({"quantity": True}, "quantity", "int_type"),
    ({"quantity": None}, "quantity", "int_type"),
    ({"package_id": "  "}, "package_id", "string_too_short"),
    ({"scheduled_at": "2030-01-01T12:15:00+05:30"}, "scheduled_at", "schedule_too_soon"),
    ({"scheduled_at": "2030-01-31T12:00:00+05:30"}, "scheduled_at", "schedule_too_far"),
    # 22:30 + 120 min (server-owned) crosses local midnight (IST).
    ({"scheduled_at": "2030-01-02T22:30:00+05:30"}, "scheduled_at", "window_crosses_local_date"),
])
def test_flag_on_invalid_package_bookings_are_rejected_and_write_nothing(
        on: TestClient, seeded_database: Database, changes: dict[str, Any], loc: str, kind: str) -> None:
    details = _error(_post(on, {**PACKAGE, **changes}))
    assert (details[0]["loc"][-1], details[0]["type"]) == (loc, kind)
    assert _customer_jobs(seeded_database) == []


def test_quantity_is_required(on: TestClient) -> None:
    body = {k: v for k, v in PACKAGE.items() if k != "quantity"}
    details = _error(_post(on, body))
    assert (details[0]["loc"], details[0]["type"]) == (["body", "quantity"], "missing")


def test_the_server_owned_duration_decides_the_local_date_rule(on: TestClient) -> None:
    # Full Deep is 120 min: 22:00 would end at 00:00 the next local date.
    assert _error(_post(on, {**PACKAGE, "scheduled_at": "2030-01-02T22:00:00+05:30"}))[0]["type"] == (
        "window_crosses_local_date")
    # 21:59 ends at 23:59, the same local date.
    assert _post(on, {**PACKAGE, "scheduled_at": "2030-01-02T21:59:00+05:30"}).status_code == 201


@pytest.mark.parametrize("field", ["package_name", "estimated_duration_minutes", "price", "customer_id"])
def test_mixing_forms_or_sending_server_owned_fields_is_rejected(on: TestClient, field: str) -> None:
    value: Any = 240 if field == "estimated_duration_minutes" else "x"
    details = _error(_post(on, {**PACKAGE, field: value}))
    assert (details[0]["loc"], details[0]["type"]) == (["body", field], "extra_forbidden")


def test_an_inactive_package_is_rejected_and_not_listed(on: TestClient, monkeypatch: pytest.MonkeyPatch,
                                                        seeded_database: Database) -> None:
    _deactivate(monkeypatch, "bathroom-full-deep")
    details = _error(_post(on, PACKAGE))
    assert (details[0]["loc"], details[0]["type"]) == (["body", "package_id"], "package_inactive")
    listed = [p["id"] for p in on.get(CATALOG, headers=CUSTOMER).json()["packages"]]
    assert listed == ["bathroom-basic", "bathroom-heavy-duty"]
    assert _customer_jobs(seeded_database) == []


# --- Idempotency -------------------------------------------------------------------------------------------


def test_a_package_replay_returns_the_original_job(on: TestClient, seeded_database: Database) -> None:
    first = _post(on, PACKAGE)
    again = _post(on, PACKAGE)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert len(_customer_jobs(seeded_database)) == 1


@pytest.mark.parametrize("changes", [{"package_id": "bathroom-basic"}, {"quantity": 2}])
def test_a_different_package_or_quantity_under_the_same_key_is_409(on: TestClient, seeded_database: Database,
                                                                    changes: dict[str, Any]) -> None:
    assert _post(on, PACKAGE).status_code == 201
    response = _post(on, {**PACKAGE, **changes})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == "This idempotency key was used for a different request."
    assert len(_customer_jobs(seeded_database)) == 1


def test_a_key_used_by_a_legacy_booking_conflicts_with_a_package_booking(on: TestClient) -> None:
    assert _post(on, LEGACY).status_code == 201
    assert _post(on, PACKAGE).status_code == 409


def test_a_replay_stays_valid_after_the_package_is_deactivated(on: TestClient,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    first = _post(on, PACKAGE)
    _deactivate(monkeypatch, "bathroom-full-deep")
    again = _post(on, PACKAGE)
    assert (again.status_code, again.json()) == (200, first.json())


def test_a_replay_stays_valid_after_the_flag_is_turned_off(on: TestClient, seeded_database: Database) -> None:
    first = _post(on, PACKAGE).json()
    for client in _app(seeded_database, enabled=False):
        again = _post(client, PACKAGE)
        assert (again.status_code, again.json()) == (200, first)


# --- Legacy validation errors (H5) ----------------------------------------------------------------------------


@pytest.mark.parametrize("client_name", ["off", "on"])
def test_an_invalid_key_and_an_invalid_body_are_reported_together_as_before(
        client_name: str, request: pytest.FixtureRequest, api: TestClient) -> None:
    """The header error first, then every body error: exactly what the
    default app reports for the same request."""
    client: TestClient = request.getfixturevalue(client_name)
    body = {**LEGACY, "package_name": "   ", "estimated_duration_minutes": "120", "price": 1}
    details = _error(_post(client, body, key="short"))
    assert details == _error(_post(api, body, key="short"))
    assert details[0]["loc"] == ["header", "Idempotency-Key"]
    assert [d["loc"] for d in details[1:]] == [["body", "package_name"], ["body", "estimated_duration_minutes"],
                                               ["body", "price"]]


@pytest.mark.parametrize("body", [[1, 2], "text", 5, None, {}, {**LEGACY, "latitude": 0, "longitude": 0}],
                         ids=["list", "string", "number", "null", "empty", "null-island"])
def test_malformed_legacy_bodies_report_the_same_errors_as_before(on: TestClient, api: TestClient,
                                                                  body: Any) -> None:
    assert _error(_post(on, body)) == _error(_post(api, body))


def test_package_errors_and_header_errors_are_reported_together(on: TestClient) -> None:
    details = _error(_post(on, {**PACKAGE, "quantity": "1"}, key=None))
    assert [d["loc"] for d in details] == [["header", "Idempotency-Key"], ["body", "quantity"]]
