"""Module 55B: the Customer App booking API, additive to Module 54.

    GET  /api/v1/customer/catalog   services + the enforced booking policy
    POST /api/v1/customer/jobs      customer account -> REQUESTED (`requested`)

Both reuse Module 54 unchanged (principal, contract, idempotency, policy);
the Module 54 `/api/v1/dev/customer/...` routes keep their own suite."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.clock import get_now
from app.customers.models import Customer
from app.customers.service import BOOKING_POLICY
from app.db.session import Database
from app.eligibility.catalog import SERVICES
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from tests.conftest import EMPLOYEE, VENDOR, bearer

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER = bearer("dev-customer-account:cust-2001")
INACTIVE = bearer("dev-customer-account:cust-1002")
UNKNOWN = bearer("dev-customer-account:cust-9999")
OPS = bearer("dev-operations:ops-1")
CATALOG = "/api/v1/customer/catalog"
JOBS = "/api/v1/customer/jobs"
KEY = "app-booking-0001"
BODY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-02T10:00:00+05:30",  # tomorrow 10:00 IST
    "estimated_duration_minutes": 240,
    "address": "22 Brigade Road",
    "area": "Ashok Nagar",
    "latitude": 12.9716,
    "longitude": 77.6070,
    "instructions": "Ring the bell twice.",
}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def _create(api: TestClient, body: dict[str, Any] | None = None, key: str | None = KEY,
            headers: dict[str, str] = CUSTOMER) -> Any:
    extra = {"Idempotency-Key": key} if key is not None else {}
    return api.post(JOBS, headers={**headers, **extra}, json=BODY if body is None else body)


def _with(**changes: Any) -> dict[str, Any]:
    return {**BODY, **changes}


def _job(db: Database, job_id: str) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job


def _count(db: Database, model: Any, *where: Any) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def _snapshot(db: Database) -> tuple[int, int, int]:
    return _count(db, Job), _count(db, JobEvent), _count(db, JobOffer)


def _validation(response: Any) -> list[dict[str, Any]]:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "validation"
    return error["details"]


# --- 1. Catalog ------------------------------------------------------------------------------------


def test_catalog_lists_the_backend_services_and_the_enforced_policy(api: TestClient) -> None:
    response = api.get(CATALOG, headers=CUSTOMER)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "services": [{"id": service_id, "name": name} for service_id, name in SERVICES.items()],
        "booking_policy": {
            "min_lead_minutes": 60,
            "max_horizon_minutes": 30 * 24 * 60,
            "min_duration_minutes": BOOKING_POLICY.min_duration_minutes,
            "max_duration_minutes": BOOKING_POLICY.max_duration_minutes,
            "service_timezone": {"name": "IST", "utc_offset_minutes": 330},
            "same_local_date": True,
        },
    }


def test_catalog_exposes_no_operational_data(api: TestClient) -> None:
    text = api.get(CATALOG, headers=CUSTOMER).text
    for internal in ("w-1001", "w-2002", "territor", "worker", "offer", "dispatch", "priority", "cost", "margin"):
        assert internal not in text.lower()


@pytest.mark.parametrize(("headers", "status"), [
    ({}, 401), (UNKNOWN, 401), (INACTIVE, 403), (OPS, 403), (VENDOR, 403), (EMPLOYEE, 403),
    (bearer("dev-customer:job-1001"), 403),
])
def test_catalog_requires_an_active_customer_account(api: TestClient, headers: dict[str, str], status: int) -> None:
    assert api.get(CATALOG, headers=headers).status_code == status


# --- 2-8. Creation ---------------------------------------------------------------------------------


def test_create_makes_one_requested_job_owned_by_the_authenticated_customer(api: TestClient,
                                                                             seeded_database: Database) -> None:
    before = _snapshot(seeded_database)

    response = _create(api)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "requested"
    assert (body["service_category"], body["package_name"], body["estimated_duration_minutes"]) == (
        "Cleaning", "Deep Home Cleaning", 240)
    assert body["scheduled_at"] == "2030-01-02T04:30:00+00:00"
    for internal in ("customer_id", "assigned_worker_id", "territory_id", "priority", "workforce_type"):
        assert internal not in body
    job = _job(seeded_database, body["id"])
    assert job.customer_id == "cust-1001"
    assert (job.status, job.territory_id, job.assigned_worker_id, job.priority) == ("requested", None, None, "normal")
    jobs, events, offers = _snapshot(seeded_database)
    assert (jobs, events, offers) == (before[0] + 1, before[1] + 1, before[2])  # one job, its `requested` event
    with seeded_database.session_factory() as session:
        event = session.scalars(select(JobEvent).where(JobEvent.job_id == body["id"])).one()
        assert (event.event_type, event.actor_type, event.actor_id) == ("requested", "customer", "cust-1001")
    assert _count(seeded_database, JobOffer, JobOffer.job_id == body["id"]) == 0  # nothing dispatched


def test_the_new_job_is_visible_to_its_owner_and_to_operations_as_requested(api: TestClient) -> None:
    job_id = _create(api).json()["id"]
    mine = api.get("/api/v1/dev/customer/jobs", headers=CUSTOMER).json()["items"]
    assert [j["id"] for j in mine if j["id"] == job_id] == [job_id]
    ops = api.get(f"/api/v1/dev/operations/jobs/{job_id}", headers=OPS).json()
    assert (ops["status"], ops["territory_id"], ops["assigned_worker_id"]) == ("requested", None, None)


@pytest.mark.parametrize("field", ["customer_id", "customer_name", "priority", "status", "territory_id",
                                   "assigned_worker_id", "workforce_type", "worker_id", "price", "payment"])
def test_a_customer_cannot_supply_server_owned_fields(api: TestClient, seeded_database: Database,
                                                      field: str) -> None:
    before = _snapshot(seeded_database)
    details = _validation(_create(api, _with(**{field: "cust-2001"})))
    assert details[0]["loc"] == ["body", field]
    assert _snapshot(seeded_database) == before


def test_ownership_comes_from_the_principal_and_other_customers_cannot_read_it(api: TestClient,
                                                                                seeded_database: Database) -> None:
    job_id = _create(api).json()["id"]
    assert _job(seeded_database, job_id).customer_id == "cust-1001"
    assert api.get(f"/api/v1/dev/customer/jobs/{job_id}", headers=OTHER).status_code == 403
    assert job_id not in [j["id"] for j in api.get("/api/v1/dev/customer/jobs", headers=OTHER).json()["items"]]
    # The same key is per customer: another customer's request under it is their own new job.
    other = _create(api, headers=OTHER)
    assert other.status_code == 201
    assert _job(seeded_database, other.json()["id"]).customer_id == "cust-2001"


# --- 9-14. Validation (BookingPolicy and contract, enforced by the backend) -------------------------


@pytest.mark.parametrize(("changes", "loc", "kind"), [
    ({"service_id": "gardening"}, "service_id", "service_unknown"),
    ({"scheduled_at": "2030-01-01T12:15:00+05:30"}, "scheduled_at", "schedule_too_soon"),   # 45 min ahead
    ({"scheduled_at": "2030-01-31T12:00:00+05:30"}, "scheduled_at", "schedule_too_far"),    # > 30 days
    ({"scheduled_at": "2030-01-02T22:00:00+05:30"}, "scheduled_at", "window_crosses_local_date"),
    ({"scheduled_at": "2030-01-02T10:00:00"}, "scheduled_at", "timezone_aware"),             # no offset
])
def test_booking_policy_violations_are_rejected_and_write_nothing(api: TestClient, seeded_database: Database,
                                                                   changes: dict[str, Any], loc: str,
                                                                   kind: str) -> None:
    before = _snapshot(seeded_database)
    details = _validation(_create(api, _with(**changes)))
    assert (details[0]["loc"][-1], details[0]["type"]) == (loc, kind)
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize(("changes", "loc"), [
    ({"package_name": "   "}, "package_name"),
    ({"package_name": "x" * 201}, "package_name"),
    ({"estimated_duration_minutes": 29}, "estimated_duration_minutes"),
    ({"estimated_duration_minutes": 481}, "estimated_duration_minutes"),
    ({"estimated_duration_minutes": "120"}, "estimated_duration_minutes"),
    ({"address": ""}, "address"),
    ({"area": ""}, "area"),
    ({"latitude": 95}, "latitude"),
])
def test_invalid_package_duration_and_location_are_rejected(api: TestClient, seeded_database: Database,
                                                            changes: dict[str, Any], loc: str) -> None:
    before = _snapshot(seeded_database)
    details = _validation(_create(api, _with(**changes)))
    assert details[0]["loc"][-1] == loc
    assert _snapshot(seeded_database) == before


def test_zero_coordinates_are_rejected(api: TestClient, seeded_database: Database) -> None:
    before = _snapshot(seeded_database)
    _validation(_create(api, _with(latitude=0, longitude=0)))
    assert _snapshot(seeded_database) == before


def test_the_last_valid_window_of_the_local_day_is_accepted(api: TestClient) -> None:
    # 20:00 IST + 240 min ends exactly at midnight -> crosses; 19:59 + 240 ends 23:59 -> same date.
    assert _create(api, _with(scheduled_at="2030-01-02T19:59:00+05:30")).status_code == 201


# --- 15-16. Idempotency ----------------------------------------------------------------------------


def test_a_replay_returns_the_original_job_and_writes_nothing(api: TestClient, seeded_database: Database) -> None:
    first = _create(api)
    after_first = _snapshot(seeded_database)

    replay = _create(api)

    assert (first.status_code, replay.status_code) == (201, 200)
    assert replay.json() == first.json()
    assert _snapshot(seeded_database) == after_first


def test_double_submission_with_one_key_creates_exactly_one_job(api: TestClient, seeded_database: Database) -> None:
    responses = [_create(api) for _ in range(3)]
    assert [r.status_code for r in responses] == [201, 200, 200]
    assert len({r.json()["id"] for r in responses}) == 1
    assert _count(seeded_database, Job, Job.customer_id == "cust-1001", Job.idempotency_key == KEY) == 1


def test_the_same_key_with_a_different_request_is_409_and_writes_nothing(api: TestClient,
                                                                         seeded_database: Database) -> None:
    _create(api)
    before = _snapshot(seeded_database)
    response = _create(api, _with(package_name="Kitchen Deep Clean"))
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == "This idempotency key was used for a different request."
    assert _snapshot(seeded_database) == before


@pytest.mark.parametrize("key", [None, "short", "has space key", "x" * 129])
def test_a_missing_or_malformed_idempotency_key_is_422(api: TestClient, seeded_database: Database,
                                                       key: str | None) -> None:
    before = _snapshot(seeded_database)
    _validation(_create(api, key=key))
    assert _snapshot(seeded_database) == before


# --- 17. Authorization -----------------------------------------------------------------------------


@pytest.mark.parametrize(("headers", "status"), [
    ({}, 401), (UNKNOWN, 401), (INACTIVE, 403), (OPS, 403), (VENDOR, 403),
    (bearer("dev-quality:qa-1"), 403), (bearer("dev-customer:job-1001"), 403),
])
def test_only_an_active_customer_account_may_create(api: TestClient, seeded_database: Database,
                                                    headers: dict[str, str], status: int) -> None:
    before = _snapshot(seeded_database)
    assert _create(api, headers=headers).status_code == status
    assert _snapshot(seeded_database) == before


# --- 18. Module 54 routes are unchanged (shared idempotency, same contract) -------------------------


def test_the_dev_route_and_the_customer_route_share_one_contract_and_one_idempotency(
        api: TestClient, seeded_database: Database) -> None:
    created = _create(api)
    via_dev = api.post("/api/v1/dev/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": KEY}, json=BODY)
    assert (created.status_code, via_dev.status_code) == (201, 200)
    assert via_dev.json() == created.json()
    assert _count(seeded_database, Job, Job.customer_id == "cust-1001", Job.idempotency_key == KEY) == 1


def test_scheduled_time_and_duration_round_trip_in_utc(api: TestClient) -> None:
    body = _create(api, _with(scheduled_at=(NOW + timedelta(days=3)).isoformat(),
                              estimated_duration_minutes=90)).json()
    assert body["scheduled_at"] == "2030-01-04T06:00:00+00:00"
    assert body["estimated_duration_minutes"] == 90
