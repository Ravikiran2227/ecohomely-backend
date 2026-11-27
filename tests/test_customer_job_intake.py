"""Module 54 Phase A: customer job intake.

    POST /dev/customer/jobs                         customer account -> REQUESTED (`requested`)
    GET  /dev/customer/jobs, /dev/customer/jobs/{id} own jobs only
    POST /dev/operations/jobs/{id}/validate          REQUESTED -> VALIDATED -> READY_FOR_DISPATCH
                                                     (`validated`, `dispatch_ready`)

and the handoff into the UNCHANGED Dispatch Queue (M52 data), dispatch
context (M48) and explicit dispatch (M49). Nothing here dispatches."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.clock import get_now
from app.customers import service as customer_service
from app.customers.models import Customer
from app.db.session import Database
from app.dispatch import service as dispatch_service
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.offers.models import JobOffer
from tests.conftest import EMPLOYEE, VENDOR, bearer, schedule_every_day

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER = bearer("dev-customer-account:cust-2001")
INACTIVE = bearer("dev-customer-account:cust-1002")
OPS = bearer("dev-operations:ops-1")
OPS_2 = bearer("dev-operations:ops-2")
ROOT = "/api/v1/dev/customer/jobs"
OPS_JOBS = "/api/v1/dev/operations/jobs"
KEY = "key-0001-abcdef"
TERRITORY = "t-north"
BODY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "  Kitchen Deep Clean  ",
    "scheduled_at": "2030-01-02T10:00:00+05:30",  # tomorrow 10:00 IST
    "estimated_duration_minutes": 120,
    "address": "  22 Brigade Road ",
    "area": "Ashok Nagar",
    "latitude": 12.9716,
    "longitude": 77.6070,
    "instructions": "Please bring a ladder.",
}
CUSTOMER_FIELDS = {"id", "status", "service_category", "package_name", "instructions", "address", "area",
                   "latitude", "longitude", "scheduled_at", "estimated_duration_minutes", "created_at",
                   "updated_at"}


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


def _create(api: TestClient, body: dict[str, Any] | None = None, key: str | None = KEY,
            headers: dict[str, str] = CUSTOMER) -> Any:
    extra = {"Idempotency-Key": key} if key is not None else {}
    return api.post(ROOT, headers={**headers, **extra}, json=BODY if body is None else body)


def _created(api: TestClient, **kwargs: Any) -> str:
    response = _create(api, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _row(db: Database, job_id: str) -> Job:
    with db.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job


def _events(db: Database, job_id: str) -> list[tuple[Any, ...]]:
    with db.session_factory() as session:
        return [(e.event_type, e.from_status, e.to_status, e.actor_type, e.actor_id, e.details)
                for e in session.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id))]


def _count(db: Database, model: Any, *where: Any) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0


def _state(db: Database) -> tuple[Any, ...]:
    with db.session_factory() as session:
        return (
            sorted((j.id, j.status, j.assigned_worker_id, j.territory_id, j.customer_id, str(j.updated_at))
                   for j in session.scalars(select(Job))),
            _count(db, JobEvent), _count(db, JobOffer),
        )


def _territory(api: TestClient, territory_id: str = TERRITORY, active: bool = True) -> None:
    response = api.put(f"/api/v1/dev/operations/territories/{territory_id}", headers=OPS,
                       json={"name": territory_id, "code": territory_id.upper(), "active": active})
    assert response.status_code == 200, response.text


def _assign_territory(api: TestClient, job_id: str, territory_id: str = TERRITORY) -> None:
    response = api.put(f"{OPS_JOBS}/{job_id}/territory", headers=OPS, json={"territory_id": territory_id})
    assert response.status_code == 200, response.text


def _validate(api: TestClient, job_id: str, headers: dict[str, str] = OPS) -> Any:
    return api.post(f"{OPS_JOBS}/{job_id}/validate", headers=headers)


def _ready_job(api: TestClient) -> str:
    """A created job with its territory, ready for operations validation."""
    job_id = _created(api)
    _territory(api)
    _assign_territory(api, job_id)
    return job_id


def _conflict(response: Any, message: str) -> dict[str, Any]:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("conflict", message)
    return error


# --- A. Creation --------------------------------------------------------------------------------------

def test_a_customer_creates_a_requested_job(api: TestClient, seeded_database: Database) -> None:
    response = _create(api)
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == CUSTOMER_FIELDS  # no owner, worker, territory, priority, offer or dispatch data
    assert {k: body[k] for k in CUSTOMER_FIELDS - {"id", "created_at", "updated_at"}} == {
        "status": "requested", "service_category": "Cleaning", "package_name": "Kitchen Deep Clean",
        "instructions": "Please bring a ladder.", "address": "22 Brigade Road", "area": "Ashok Nagar",
        "latitude": 12.9716, "longitude": 77.607, "scheduled_at": "2030-01-02T04:30:00+00:00",
        "estimated_duration_minutes": 120,
    }
    assert body["id"].startswith("job-") and len(body["id"]) == 36
    assert body["created_at"] == body["updated_at"] == NOW.isoformat()
    job = _row(seeded_database, body["id"])
    assert (job.customer_id, job.customer_name, job.priority, job.status, job.territory_id,
            job.assigned_worker_id, job.idempotency_key) == (
        "cust-1001", "Test Customer", "normal", "requested", None, None, KEY)
    assert len(job.request_fingerprint or "") == 64
    assert _events(seeded_database, body["id"]) == [
        ("requested", None, "requested", "customer", "cust-1001", None)]
    assert _count(seeded_database, JobOffer, JobOffer.job_id == body["id"]) == 0


def test_optional_instructions_and_service_id_normalisation(api: TestClient, seeded_database: Database) -> None:
    body = {**BODY, "service_id": "  AC Servicing ", "instructions": "   "}
    del body["instructions"]
    job_id = _created(api, body={**body, "service_id": " AC Servicing "})
    assert (_row(seeded_database, job_id).service_category, _row(seeded_database, job_id).instructions) == (
        "AC Servicing", None)
    blank = _created(api, body={**BODY, "instructions": "   "}, key="key-0002-abcdef")
    assert _row(seeded_database, blank).instructions is None


# --- B. Request validation (422, nothing written) -------------------------------------------------------

_INVALID: list[tuple[str, dict[str, Any]]] = [
    ("missing field", {k: v for k, v in BODY.items() if k != "address"}),
    ("worker_id", {**BODY, "worker_id": "w-1001"}),
    ("assigned_worker_id", {**BODY, "assigned_worker_id": "w-1001"}),
    ("status", {**BODY, "status": "ready_for_dispatch"}),
    ("territory_id", {**BODY, "territory_id": TERRITORY}),
    ("priority", {**BODY, "priority": "urgent"}),
    ("customer_id", {**BODY, "customer_id": "cust-2001"}),
    ("customer_name", {**BODY, "customer_name": "Someone"}),
    ("offer field", {**BODY, "offer_id": "offer-1"}),
    ("dispatch field", {**BODY, "valid_for_minutes": 30}),
    ("unknown service", {**BODY, "service_id": "gardening"}),
    ("blank service", {**BODY, "service_id": "  "}),
    ("blank package", {**BODY, "package_name": "   "}),
    ("long package", {**BODY, "package_name": "x" * 201}),
    ("long address", {**BODY, "address": "x" * 301}),
    ("long area", {**BODY, "area": "x" * 101}),
    ("long instructions", {**BODY, "instructions": "x" * 1001}),
    ("latitude range", {**BODY, "latitude": 90.5}),
    ("longitude range", {**BODY, "longitude": -181}),
    ("null island", {**BODY, "latitude": 0, "longitude": 0}),
    ("no offset", {**BODY, "scheduled_at": "2030-01-02T10:00:00"}),
    ("not a time", {**BODY, "scheduled_at": "tomorrow"}),
    ("too soon", {**BODY, "scheduled_at": "2030-01-01T12:29:00+05:30"}),  # NOW + 59 min
    ("in the past", {**BODY, "scheduled_at": "2029-12-31T10:00:00+05:30"}),
    ("too far", {**BODY, "scheduled_at": "2030-01-31T12:00:00+05:30"}),  # > NOW + 30 days
    ("crosses the IST date", {**BODY, "scheduled_at": "2030-01-02T22:30:00+05:30"}),  # 22:30 + 2h
    ("ends at IST midnight", {**BODY, "scheduled_at": "2030-01-02T22:00:00+05:30"}),
    ("duration too short", {**BODY, "estimated_duration_minutes": 29}),
    ("duration too long", {**BODY, "estimated_duration_minutes": 481}),
    ("duration fraction", {**BODY, "estimated_duration_minutes": 120.5}),
    ("duration string", {**BODY, "estimated_duration_minutes": "120"}),
]


@pytest.mark.parametrize("label, body", _INVALID, ids=[label for label, _ in _INVALID])
def test_invalid_requests_are_422_and_create_nothing(api: TestClient, seeded_database: Database, label: str,
                                                     body: dict[str, Any]) -> None:
    before = _state(seeded_database)
    response = _create(api, body=body)
    assert response.status_code == 422, (label, response.text)
    assert response.json()["error"]["code"] == "validation"
    assert _state(seeded_database) == before


def test_schedule_rejections_name_the_rule(api: TestClient) -> None:
    for scheduled_at, kind in (("2030-01-01T12:29:00+05:30", "schedule_too_soon"),
                               ("2030-01-31T12:00:00+05:30", "schedule_too_far"),
                               ("2030-01-02T22:30:00+05:30", "window_crosses_local_date")):
        details = _create(api, body={**BODY, "scheduled_at": scheduled_at}).json()["error"]["details"]
        assert details == [{"loc": ["body", "scheduled_at"], "msg": details[0]["msg"], "type": kind}]
    # The boundaries themselves are inside the window.
    assert _create(api, body={**BODY, "scheduled_at": "2030-01-01T12:30:00+05:30"}).status_code == 201
    assert _create(api, body={**BODY, "scheduled_at": "2030-01-31T11:30:00+05:30"},
                   key="key-0002-abcdef").status_code == 201


@pytest.mark.parametrize("key", [None, "short", "x" * 129, "has space1", "bad/char/01"])
def test_invalid_idempotency_key_is_422(api: TestClient, seeded_database: Database, key: str | None) -> None:
    before = _state(seeded_database)
    response = _create(api, key=key)
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["loc"] == ["header", "Idempotency-Key"]
    assert _state(seeded_database) == before


# --- C. Idempotency --------------------------------------------------------------------------------------

def test_a_replay_returns_the_same_job_and_writes_nothing(api: TestClient, seeded_database: Database) -> None:
    first = _create(api)
    before = _state(seeded_database)
    # The same request again: a retry, double tap or timeout retry — even with
    # different whitespace / offset, the normalised request is the same.
    retry = _create(api, body={**BODY, "package_name": "Kitchen Deep Clean",
                               "scheduled_at": "2030-01-02T04:30:00+00:00"})
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert _state(seeded_database) == before
    assert len(_events(seeded_database, first.json()["id"])) == 1


def test_a_replay_after_the_booking_window_moved_still_returns_the_job(api: TestClient,
                                                                      seeded_database: Database) -> None:
    job_id = _created(api)
    _at(api, NOW + timedelta(days=2))  # the original time is now in the past
    replay = _create(api)
    assert (replay.status_code, replay.json()["id"]) == (200, job_id)


def test_the_same_key_with_a_different_request_is_409(api: TestClient, seeded_database: Database) -> None:
    _created(api)
    before = _state(seeded_database)
    error = _conflict(_create(api, body={**BODY, "estimated_duration_minutes": 90}),
                      "This idempotency key was used for a different request.")
    assert error["details"] == {"idempotency_key": KEY}
    assert _state(seeded_database) == before


def test_different_customers_may_use_the_same_key(api: TestClient, seeded_database: Database) -> None:
    mine = _created(api)
    theirs = _created(api, headers=OTHER)
    assert mine != theirs
    assert (_row(seeded_database, theirs).customer_id, _row(seeded_database, theirs).customer_name) == (
        "cust-2001", "Second Customer")


def _race_creation(monkeypatch: pytest.MonkeyPatch, competitor: Any) -> None:
    """Runs `competitor` (committed in its own session) after this request
    found no job for its key and before its insert."""
    original = customer_service.check_new_request
    pending = [competitor]

    def racing(*args: Any, **kwargs: Any) -> Any:
        if pending:
            pending.pop()()
        return original(*args, **kwargs)

    monkeypatch.setattr(customer_service, "check_new_request", racing)


def _competing_create(db: Database, body: dict[str, Any]) -> Any:
    def run() -> None:
        from app.customers.schemas import CustomerJobRequest
        with db.session_factory() as session, session.begin():
            customer = session.get(Customer, "cust-1001")
            assert customer is not None
            customer_service.create_customer_job(session, customer, KEY,
                                                 CustomerJobRequest.model_validate(body).model_dump(), NOW)
    return run


def test_a_concurrent_duplicate_recovers_from_the_unique_index(api: TestClient, seeded_database: Database,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    _race_creation(monkeypatch, _competing_create(seeded_database, BODY))
    response = _create(api)
    assert response.status_code == 200, response.text  # the loser returns the winner's job
    jobs = _count(seeded_database, Job, Job.customer_id == "cust-1001")
    assert jobs == 1
    assert _events(seeded_database, response.json()["id"]) == [
        ("requested", None, "requested", "customer", "cust-1001", None)]
    assert _count(seeded_database, JobEvent, JobEvent.event_type == "requested") == 1


def test_a_concurrent_different_request_under_the_same_key_is_409(api: TestClient, seeded_database: Database,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    _race_creation(monkeypatch, _competing_create(seeded_database, {**BODY, "estimated_duration_minutes": 60}))
    _conflict(_create(api), "This idempotency key was used for a different request.")
    assert _count(seeded_database, Job, Job.customer_id == "cust-1001") == 1
    assert _count(seeded_database, JobEvent, JobEvent.event_type == "requested") == 1


def test_a_failure_while_creating_leaves_no_job_and_no_event(api: TestClient, seeded_database: Database,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("simulated failure writing the requested event")

    monkeypatch.setattr(customer_service, "record_job_event", broken)
    before = _state(seeded_database)
    response = _create(api)
    assert response.status_code == 500
    assert _state(seeded_database) == before


# --- D. Customer authorization -------------------------------------------------------------------------

_DENIED: list[tuple[str, dict[str, str], int]] = [
    ("no token", {}, 401),
    ("invalid token", bearer("nonsense"), 401),
    ("unknown customer", bearer("dev-customer-account:cust-9999"), 401),
    ("inactive customer", INACTIVE, 403),
    ("worker", VENDOR, 403),
    ("employee", EMPLOYEE, 403),
    ("operations", OPS, 403),
    ("quality", bearer("dev-quality:qa-1"), 403),
    ("per-job customer principal", bearer("dev-customer:job-1005"), 403),
]


@pytest.mark.parametrize("label, headers, status", _DENIED, ids=[label for label, _, _ in _DENIED])
def test_only_an_active_customer_account_may_use_the_customer_api(api: TestClient, seeded_database: Database,
                                                                 label: str, headers: dict[str, str],
                                                                 status: int) -> None:
    job_id = _created(api)
    before = _state(seeded_database)
    for response in (_create(api, headers=headers, key="key-0009-abcdef"), api.get(ROOT, headers=headers),
                     api.get(f"{ROOT}/{job_id}", headers=headers)):
        assert response.status_code == status, (label, response.text)
        assert response.json()["error"]["code"] == ("forbidden" if status == 403 else "unauthorized")
    assert _state(seeded_database) == before


def test_customers_list_only_their_own_jobs_newest_first(api: TestClient) -> None:
    first = _created(api)
    _at(api, NOW + timedelta(minutes=1))
    second = _created(api, key="key-0002-abcdef")
    theirs = _created(api, headers=OTHER)
    page = api.get(ROOT, headers=CUSTOMER).json()
    assert ([j["id"] for j in page["items"]], page["total"], page["limit"], page["offset"], page["has_more"]) == (
        [second, first], 2, 20, 0, False)
    assert set(page["items"][0]) == CUSTOMER_FIELDS
    assert [j["id"] for j in api.get(ROOT, headers=OTHER).json()["items"]] == [theirs]
    paged = api.get(f"{ROOT}?limit=1&offset=1", headers=CUSTOMER).json()
    assert ([j["id"] for j in paged["items"]], paged["has_more"]) == ([first], False)
    for query in ("limit=0", "limit=51", "offset=-1"):
        assert api.get(f"{ROOT}?{query}", headers=CUSTOMER).status_code == 422


def test_a_customer_reads_only_their_own_job(api: TestClient) -> None:
    mine = _created(api)
    theirs = _created(api, headers=OTHER)
    assert api.get(f"{ROOT}/{mine}", headers=CUSTOMER).json()["id"] == mine
    denied = api.get(f"{ROOT}/{theirs}", headers=CUSTOMER)
    assert (denied.status_code, denied.json()["error"]["message"]) == (403, "This job belongs to another customer.")
    legacy = api.get(f"{ROOT}/job-1005", headers=CUSTOMER)  # seeded, no customer owns it
    assert legacy.status_code == 403
    unknown = api.get(f"{ROOT}/job-nope", headers=CUSTOMER)
    assert (unknown.status_code, unknown.json()["error"]["message"]) == (404, "Job not found.")


# --- E. Operations validation -----------------------------------------------------------------------

def test_operations_validate_and_release_a_customer_job(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    response = _validate(api, job_id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["id"], body["status"], body["assigned_worker_id"], body["territory_id"], body["customer_name"]) == (
        job_id, "ready_for_dispatch", None, TERRITORY, "Test Customer")
    job = _row(seeded_database, job_id)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)
    assert _events(seeded_database, job_id) == [
        ("requested", None, "requested", "customer", "cust-1001", None),
        ("validated", "requested", "validated", "system", None, {"requested_by": "ops-1", "territory_id": TERRITORY}),
        ("dispatch_ready", "validated", "ready_for_dispatch", "system", None, {"requested_by": "ops-1"}),
    ]
    assert _count(seeded_database, JobOffer, JobOffer.job_id == job_id) == 0
    assert _count(seeded_database, JobEvent, JobEvent.event_type == "dispatch_reopened") == 0
    # The customer sees the new status, nothing else.
    assert api.get(f"{ROOT}/{job_id}", headers=CUSTOMER).json()["status"] == "ready_for_dispatch"


@pytest.mark.parametrize("headers, status", [
    (CUSTOMER, 403), (VENDOR, 403), (bearer("dev-quality:qa-1"), 403), (bearer("dev-customer:job-1"), 403),
    ({}, 401),
])
def test_only_operations_validate(api: TestClient, seeded_database: Database, headers: dict[str, str],
                                  status: int) -> None:
    job_id = _ready_job(api)
    before = _state(seeded_database)
    assert _validate(api, job_id, headers=headers).status_code == status
    assert _state(seeded_database) == before


@pytest.mark.parametrize("method", ["get", "put", "patch", "delete"])
def test_only_post_validates(api: TestClient, method: str) -> None:
    assert getattr(api, method)(f"{OPS_JOBS}/job-1005/validate", headers=OPS).status_code == 405


# --- F. Validation failures (job stays REQUESTED, nothing written) ---------------------------------

def _refused(api: TestClient, db: Database, job_id: str, failures: list[str]) -> None:
    before = _state(db)
    error = _conflict(_validate(api, job_id), "This job cannot be validated.")
    assert error["details"] == {"validation_failures": failures}
    assert _state(db) == before
    assert _row(db, job_id).status == "requested"
    assert [e[0] for e in _events(db, job_id)] == ["requested"]


def _set(db: Database, model: Any, key: str, **values: Any) -> None:
    """Test-only state construction (no supported flow produces it)."""
    with db.session_factory() as session, session.begin():
        row = session.get(model, key)
        assert row is not None
        for name, value in values.items():
            setattr(row, name, value)


def test_no_territory(api: TestClient, seeded_database: Database) -> None:
    _refused(api, seeded_database, _created(api), ["territory_missing"])


def test_inactive_territory(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    _territory(api, active=False)
    _refused(api, seeded_database, job_id, ["territory_inactive"])


def test_inactive_customer(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    _set(seeded_database, Customer, "cust-1001", active=False)
    _refused(api, seeded_database, job_id, ["customer_inactive"])


def test_unknown_service(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    _set(seeded_database, Job, job_id, service_category="Gardening")
    _refused(api, seeded_database, job_id, ["service_unknown"])


def test_schedule_passed(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    _at(api, datetime(2030, 1, 2, 4, 30, tzinfo=UTC) - timedelta(minutes=59))  # inside the lead time
    _refused(api, seeded_database, job_id, ["schedule_in_past"])


def test_every_failure_is_reported_at_once(api: TestClient, seeded_database: Database) -> None:
    job_id = _created(api)
    _set(seeded_database, Customer, "cust-1001", active=False)
    _set(seeded_database, Job, job_id, service_category="Gardening")
    _at(api, NOW + timedelta(days=2))
    _refused(api, seeded_database, job_id,
             ["customer_inactive", "service_unknown", "schedule_in_past", "territory_missing"])


def test_a_job_no_longer_requested_is_refused(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    assert _validate(api, job_id).status_code == 200
    before = _state(seeded_database)
    error = _conflict(_validate(api, job_id, headers=OPS_2), "This job is not awaiting validation.")
    assert error["details"] == {"current_status": "ready_for_dispatch"}
    assert _state(seeded_database) == before
    assert [e[0] for e in _events(seeded_database, job_id)] == ["requested", "validated", "dispatch_ready"]
    # A seeded (legacy) job is never "awaiting validation" either.
    _conflict(_validate(api, "job-1005"), "This job is not awaiting validation.")


def test_an_assigned_job_is_refused(api: TestClient, seeded_database: Database) -> None:
    job_id = _ready_job(api)
    _set(seeded_database, Job, job_id, assigned_worker_id="w-1001")
    before = _state(seeded_database)
    error = _conflict(_validate(api, job_id), "This job is not awaiting validation.")
    assert error["details"] == {"current_status": "requested"}
    assert _state(seeded_database) == before


def test_an_unknown_job_is_404(api: TestClient, seeded_database: Database) -> None:
    before = _state(seeded_database)
    response = _validate(api, "job-nope")
    assert (response.status_code, response.json()["error"]["message"]) == (404, "Job not found.")
    assert _state(seeded_database) == before


def test_a_lost_race_is_409_and_writes_nothing_more(api: TestClient, seeded_database: Database,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Another operator validates the job after this request's checks and
    before its guarded write: exactly one validation, the winner's."""
    job_id = _ready_job(api)
    original = customer_service.validation_failures
    original_validate = customer_service.validate_customer_job
    pending = [True]

    def racing(*args: Any, **kwargs: Any) -> Any:
        if pending:
            pending.pop()
            with seeded_database.session_factory() as session, session.begin():
                original_validate(session, job_id, "ops-2", NOW)
        return original(*args, **kwargs)

    monkeypatch.setattr(customer_service, "validation_failures", racing)
    _conflict(_validate(api, job_id), "This job was changed by another request.")
    assert _events(seeded_database, job_id)[1:] == [
        ("validated", "requested", "validated", "system", None, {"requested_by": "ops-2", "territory_id": TERRITORY}),
        ("dispatch_ready", "validated", "ready_for_dispatch", "system", None, {"requested_by": "ops-2"}),
    ]
    assert _row(seeded_database, job_id).status == "ready_for_dispatch"


# --- G. Atomicity ---------------------------------------------------------------------------------------

def test_a_failure_after_the_first_transition_rolls_both_back(api: TestClient, seeded_database: Database,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _ready_job(api)
    before = _state(seeded_database)
    original = customer_service.compare_and_set

    def second_step_fails(*args: Any, **kwargs: Any) -> Any:
        if kwargs["target"].value == "ready_for_dispatch":
            raise RuntimeError("simulated failure between VALIDATED and READY_FOR_DISPATCH")
        return original(*args, **kwargs)

    monkeypatch.setattr(customer_service, "compare_and_set", second_step_fails)
    response = _validate(api, job_id)
    assert response.status_code == 500
    assert "Traceback" not in response.text
    assert _state(seeded_database) == before
    assert _row(seeded_database, job_id).status == "requested"
    assert [e[0] for e in _events(seeded_database, job_id)] == ["requested"]  # no validated / dispatch_ready


# --- H. No dispatch -------------------------------------------------------------------------------------

def test_validation_never_dispatches_or_reads_the_workforce(api: TestClient, seeded_database: Database,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = _ready_job(api)

    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("customer intake must never dispatch or evaluate workers")

    for name in ("offer_job", "preview", "reconcile", "load_dispatchable_job", "find_candidates",
                 "evaluate_candidates", "rank_candidates", "require_capacity", "dispatch_context"):
        monkeypatch.setattr(dispatch_service.DispatchService, name, forbidden)
    for name in ("eligibility_for", "availability_for", "capacity_for", "lock_worker"):
        monkeypatch.setattr(dispatch_service, name, forbidden)
    assert _validate(api, job_id).status_code == 200
    assert _count(seeded_database, JobOffer, JobOffer.job_id == job_id) == 0
    job = _row(seeded_database, job_id)
    assert (job.status, job.assigned_worker_id) == ("ready_for_dispatch", None)


# --- I. Handoff: the existing M52 queue, M48 context and M49 dispatch, unchanged --------------------------

def test_a_validated_customer_job_flows_into_the_existing_dispatch(api: TestClient,
                                                                  seeded_database: Database) -> None:
    schedule_every_day(seeded_database, "w-1001", "w-2002")
    job_id = _ready_job(api)
    covered = api.put(f"/api/v1/dev/operations/workers/w-1001/territories/{TERRITORY}", headers=OPS,
                      json={"active": True})
    assert covered.status_code == 200, covered.text
    assert _validate(api, job_id).status_code == 200

    # M52: the Dispatch Queue's own query.
    queue = api.get(f"{OPS_JOBS}?status=ready_for_dispatch", headers=OPS).json()
    assert queue["items"][0]["id"] == job_id  # newest first
    assert {j["id"] for j in queue["items"]} >= {job_id, "job-1005"}

    # M48: dispatchable, unassigned, no pending offer, the territory applied.
    context = api.get(f"{OPS_JOBS}/{job_id}/dispatch-context", headers=OPS).json()
    assert (context["dispatchable"], context["assigned_worker_id"], context["territory_id"],
            context["pending_offers"], context["reconciliation_pending"]) == (True, None, TERRITORY, [], False)
    by_worker = {c["worker_id"]: c["exclusion_reasons"] for c in context["candidates"]}
    assert by_worker["w-1001"] == []
    assert "territory_not_covered" in by_worker["w-2002"]

    # M49: the existing explicit dispatch, the backend choosing the worker.
    dispatched = api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/offer", headers=OPS, json={"valid_for_minutes": 30})
    assert dispatched.status_code == 200, dispatched.text
    assert (dispatched.json()["job"]["status"], dispatched.json()["offer"]["worker_id"]) == ("offered", "w-1001")
    assert [e[0] for e in _events(seeded_database, job_id)] == [
        "requested", "validated", "dispatch_ready", "offered"]  # never dispatch_reopened


def test_the_per_job_customer_principal_still_confirms_jobs(api: TestClient, seeded_database: Database) -> None:
    """The existing `dev-customer:<job_id>` contract is untouched, and the
    account principal is not accepted on that route."""
    url = "/api/v1/dev/customer/jobs/job-1001/confirmation"
    account = api.post(url, headers=CUSTOMER, json={"decision": "confirmed"})
    assert (account.status_code, account.json()["error"]["message"]) == (403, "Only the customer may make this decision.")
    per_job = api.post(url, headers=bearer("dev-customer:job-1001"), json={"decision": "confirmed"})
    assert per_job.status_code == 409  # its usual answer for a job not yet awaiting confirmation
