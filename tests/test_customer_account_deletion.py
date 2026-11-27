"""M8: `GET /api/v1/customer/account/deletion` — READ-ONLY account-deletion
eligibility. Deletion itself is not available (retention policy not
approved): `available` is always false and nothing is ever changed."""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.clock import get_now
from app.customers import account_deletion
from app.customers.models import Customer
from app.db.session import Database
from app.jobs.enums import TERMINAL_STATUSES, JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from tests.conftest import bearer

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER = bearer("dev-customer-account:cust-2001")
INACTIVE = bearer("dev-customer-account:cust-1002")
UNKNOWN = bearer("dev-customer-account:cust-9999")
OPS = bearer("dev-operations:ops-1")
DELETION = "/api/v1/customer/account/deletion"
JOBS = "/api/v1/customer/jobs"
BODY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240,
    "address": "22 Brigade Road",
    "area": "Ashok Nagar",
    "latitude": 12.9716,
    "longitude": 77.6070,
}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    api.app.dependency_overrides[get_now] = lambda: NOW  # type: ignore[attr-defined]
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def _book(api: TestClient, key: str, headers: dict[str, str] = CUSTOMER) -> str:
    response = api.post(JOBS, headers={**headers, "Idempotency-Key": key}, json=BODY)
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _set_status(db: Database, job_id: str, status: JobStatus) -> None:
    with db.session_factory() as session, session.begin():
        job = session.get(Job, job_id)
        assert job is not None
        job.status = status


def _snapshot(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        customers = tuple(session.execute(select(Customer.id, Customer.name, Customer.phone_e164, Customer.active)
                                          .order_by(Customer.id)).all())
        jobs = tuple(session.execute(select(Job.id, Job.status, Job.customer_id, Job.customer_name, Job.address)
                                     .order_by(Job.id)).all())
        events = session.scalar(select(func.count()).select_from(JobEvent))
    return customers, jobs, events


def test_no_bookings_is_still_not_available(api: TestClient) -> None:
    response = api.get(DELETION, headers=CUSTOMER)
    assert response.status_code == 200, response.text
    assert response.json() == {"available": False, "eligible": False, "active_bookings": 0,
                               "blocked_by": ["not_available"]}


def test_counts_only_the_customers_bookings_that_are_not_completed(api: TestClient,
                                                                   seeded_database: Database) -> None:
    first = _book(api, "deletion-0001")
    second = _book(api, "deletion-0002")
    _book(api, "deletion-0003", headers=OTHER)  # another customer's booking never counts
    body = api.get(DELETION, headers=CUSTOMER).json()
    assert body["active_bookings"] == 2
    assert body["blocked_by"] == ["not_available", "active_bookings"]
    assert body["eligible"] is False

    _set_status(seeded_database, first, JobStatus.COMPLETED)
    assert api.get(DELETION, headers=CUSTOMER).json()["active_bookings"] == 1
    _set_status(seeded_database, second, JobStatus.COMPLETED)
    body = api.get(DELETION, headers=CUSTOMER).json()
    assert body["active_bookings"] == 0
    assert body["blocked_by"] == ["not_available"]
    assert body["eligible"] is False  # still: no deletion command exists


# Instant Cycle 2: CANCELLED and NO_SHOW are finished too (`TERMINAL_STATUSES`);
# they are covered in tests/test_instant_batch_a.py (they need their recorded times).
@pytest.mark.parametrize("status", [s for s in JobStatus if s not in TERMINAL_STATUSES])
def test_every_status_but_completed_is_active(api: TestClient, seeded_database: Database,
                                              status: JobStatus) -> None:
    job_id = _book(api, "deletion-status-01")
    _set_status(seeded_database, job_id, status)
    assert api.get(DELETION, headers=CUSTOMER).json()["active_bookings"] == 1


def test_read_only_nothing_changes(api: TestClient, seeded_database: Database) -> None:
    _book(api, "deletion-0001")
    before = _snapshot(seeded_database)
    for _ in range(3):
        assert api.get(DELETION, headers=CUSTOMER).status_code == 200
    assert _snapshot(seeded_database) == before


def test_no_write_methods(api: TestClient) -> None:
    for method in ("post", "put", "patch", "delete"):
        assert getattr(api, method)(DELETION, headers=CUSTOMER).status_code == 405


def test_authentication_and_access(api: TestClient) -> None:
    assert api.get(DELETION).status_code == 401
    assert api.get(DELETION, headers=UNKNOWN).status_code in (401, 403)
    assert api.get(DELETION, headers=INACTIVE).status_code == 403
    assert api.get(DELETION, headers=OPS).status_code in (401, 403)  # not a customer credential


def test_eligible_only_when_available_and_nothing_active(monkeypatch: pytest.MonkeyPatch, api: TestClient,
                                                         seeded_database: Database) -> None:
    # The rule the future command will rely on; deletion stays unavailable in
    # the shipped code (asserted by the other tests).
    monkeypatch.setattr(account_deletion, "DELETION_AVAILABLE", True)
    assert api.get(DELETION, headers=CUSTOMER).json() == {"available": True, "eligible": True,
                                                          "active_bookings": 0, "blocked_by": []}
    _book(api, "deletion-0001")
    assert api.get(DELETION, headers=CUSTOMER).json() == {"available": True, "eligible": False,
                                                          "active_bookings": 1,
                                                          "blocked_by": ["active_bookings"]}


def test_shipped_code_never_offers_deletion() -> None:
    assert account_deletion.DELETION_AVAILABLE is False
