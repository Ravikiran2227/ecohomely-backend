"""Phase 1 (functional completion): one booking driven end to end through
the REAL HTTP routes of every party, against one database.

Customer App -> Operations (Management App) -> Worker App -> Customer App ->
Quality, exactly the requests those clients send:

    POST /customer/session · GET /customer/catalog · POST /customer/jobs (+ replay)
    PUT  /dev/operations/territories/{id} · PUT .../workers/{id}/territories/{id}
    PUT  .../workers/{id}/skills|qualifications|capacity|schedule · PUT /worker/availability
    PUT  /dev/operations/jobs/{id}/territory · POST .../validate · GET .../dispatch-context
    POST /dev/dispatch/jobs/{id}/offer
    GET  /worker/offers · POST /worker/offers/{id}/accept
    POST /worker/jobs/{id}/start-journey|arrive|confirm-scope|start|checklist|evidence
    GET  /customer/jobs/{id}/completion · POST /customer/jobs/{id}/confirmation
    POST /dev/quality/jobs/{id}/review
    GET  /customer/jobs|/{id}|/{id}/timeline · GET /dev/operations/jobs/{id}/events

Only the rows no API creates are inserted directly: the worker and customer
accounts. Nothing here changes a rule; it asserts the existing ones.

Always runs on file-backed SQLite; also runs on PostgreSQL when
`ECOHOMELY_TEST_POSTGRES_URL` points at a DISPOSABLE database (its schema is
dropped and recreated)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.main import create_app
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.disposable_db import assert_disposable, disposable_postgres_url

# Set only to a provably disposable database (`tests/disposable_db.py`).
PG_URL = disposable_postgres_url()

API = "/api/v1"
OPS = bearer("dev-operations:ops-e2e")
QUALITY = bearer("dev-quality:qa-e2e")
CUSTOMER = bearer("dev-customer-account:cust-e2e")
OTHER_CUSTOMER = bearer("dev-customer-account:cust-other")
WORKER_ID, OTHER_WORKER_ID = "w-e2e", "w-other"
WORKER = bearer(f"dev:{WORKER_ID}:employee")
OTHER_WORKER = bearer(f"dev:{OTHER_WORKER_ID}:employee")
TERRITORY = "terr-e2e"

# Booked on Tuesday 2030-01-01 12:00 UTC for Thursday 10:00 IST.
BOOKED_AT = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
SERVICE_AT = datetime(2030, 1, 3, 4, 30, tzinfo=UTC)
LAT, LNG = 12.9716, 77.5946

BOOKING = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-03T10:00:00+05:30",
    "estimated_duration_minutes": 120,
    "address": "1 Test Street",
    "area": "Indiranagar",
    "latitude": LAT,
    "longitude": LNG,
    "instructions": "Ring twice.",
}


# (event_type, from_status, to_status, actor_type) of every job event, in order, for
# the successful lifecycle below — the `JobEventType`s and transitions of
# `app/jobs/events.py` / `app/jobs/transitions.py`, as recorded by a real run.
EXPECTED_HISTORY = [
    ("requested", None, "requested", "customer"),
    ("validated", "requested", "validated", "system"),
    ("dispatch_ready", "validated", "ready_for_dispatch", "system"),
    ("offered", "ready_for_dispatch", "offered", "system"),
    ("accepted", "offered", "accepted", "worker"),
    ("journey_started", "accepted", "en_route", "worker"),
    ("arrived", "en_route", "arrived", "worker"),
    ("scope_confirmed", "arrived", "scope_confirmed", "worker"),
    ("started", "scope_confirmed", "in_progress", "worker"),
    ("checklist_completed", "in_progress", "checklist_completed", "worker"),
    ("evidence_submitted", "checklist_completed", "evidence_submitted", "worker"),
    ("customer_confirmed", "evidence_submitted", "customer_confirmation", "customer"),
    ("quality_review_started", "customer_confirmation", "quality_review", "system"),
    ("quality_passed", "quality_review", "completed", "quality_reviewer"),
]


class Clock:
    def __init__(self) -> None:
        self.now = BOOKED_AT


def _schema(database: Database) -> None:
    assert_disposable(database.engine)
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        for worker_id in (WORKER_ID, OTHER_WORKER_ID):
            session.add(Worker(id=worker_id, workforce_type="employee", name=f"Ravi {worker_id}",
                               phone=f"+9190000{worker_id[-4:]}", service_category="Cleaning", active=True))
        session.add_all([Customer(id="cust-e2e", name="E2E Customer", active=True),
                         Customer(id="cust-other", name="Other Customer", active=True)])


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 'e2e.db'}")
    _schema(db)
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def api(database: Database, clock: Clock) -> Iterator[TestClient]:
    app = create_app(make_settings(), database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock.now
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, f"{response.request.method} {response.request.url}: " \
                                           f"{response.status_code} {response.text}"
    return response.json()


def _prepare_operations(api: TestClient) -> None:
    """Operations set-up through the existing dev operations routes."""
    _ok(api.put(f"{API}/dev/operations/territories/{TERRITORY}", headers=OPS,
                json={"name": "Indiranagar", "code": "IND", "active": True}))
    for worker_id, headers in ((WORKER_ID, WORKER), (OTHER_WORKER_ID, OTHER_WORKER)):
        base = f"{API}/dev/operations/workers/{worker_id}"
        _ok(api.put(f"{base}/territories/{TERRITORY}", headers=OPS, json={"active": True}))
        _ok(api.put(f"{base}/skills/cleaning", headers=OPS, json={"level": "basic", "status": "active"}))
        _ok(api.put(f"{base}/qualifications/cleaning", headers=OPS, json={"status": "approved"}))
        _ok(api.put(f"{base}/capacity", headers=OPS, json={"max_capacity": 3}))
        _ok(api.put(f"{base}/schedule", headers=OPS, json={"entries": [
            {"day_of_week": day, "start_time": "08:00", "end_time": "20:00"} for day in range(7)]}))
        _ok(api.put(f"{API}/worker/availability", headers=headers, json={"status": "available"}))


def test_booking_lifecycle_from_creation_to_completion(api: TestClient, clock: Clock) -> None:
    # --- Customer App: session, catalog, booking (and its idempotent replay) ---
    session = _ok(api.post(f"{API}/customer/session", headers=CUSTOMER, json={}))
    assert session["customer"]["id"] == "cust-e2e"
    catalog = _ok(api.get(f"{API}/customer/catalog", headers=CUSTOMER))
    assert "cleaning" in {s["id"] for s in catalog["services"]}

    booking_headers = {**CUSTOMER, "Idempotency-Key": "e2e-booking-0001"}
    created = _ok(api.post(f"{API}/customer/jobs", headers=booking_headers, json=BOOKING), 201)
    job_id = created["id"]
    assert created["status"] == "requested"
    replay = _ok(api.post(f"{API}/customer/jobs", headers=booking_headers, json=BOOKING), 200)
    assert replay["id"] == job_id
    assert _ok(api.get(f"{API}/customer/jobs", headers=CUSTOMER))["total"] == 1

    # Isolation: another customer cannot see it; no other principal may use the customer API.
    assert api.get(f"{API}/customer/jobs/{job_id}", headers=OTHER_CUSTOMER).status_code == 403
    assert _ok(api.get(f"{API}/customer/jobs", headers=OTHER_CUSTOMER))["total"] == 0
    assert api.get(f"{API}/customer/jobs/{job_id}", headers=WORKER).status_code in (401, 403)

    # --- Management App: territory, validation, dispatch ---
    _prepare_operations(api)
    # A job without a territory is refused by validation and stays REQUESTED.
    refused = api.post(f"{API}/dev/operations/jobs/{job_id}/validate", headers=OPS)
    assert refused.status_code == 409, refused.text
    _ok(api.put(f"{API}/dev/operations/jobs/{job_id}/territory", headers=OPS, json={"territory_id": TERRITORY}))
    validated = _ok(api.post(f"{API}/dev/operations/jobs/{job_id}/validate", headers=OPS))
    assert validated["status"] == "ready_for_dispatch"

    context = _ok(api.get(f"{API}/dev/operations/jobs/{job_id}/dispatch-context", headers=OPS))
    assert context["job_status"] == "ready_for_dispatch"
    assert context["territory_id"] == TERRITORY
    dispatched = _ok(api.post(f"{API}/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                              json={"valid_for_minutes": 30, "worker_id": WORKER_ID}))
    offer_id = dispatched["offer"]["id"]
    assert dispatched["job"]["status"] == "offered"
    # A second dispatch while the offer is pending is refused (no duplicate offer).
    assert api.post(f"{API}/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                    json={"valid_for_minutes": 30, "worker_id": OTHER_WORKER_ID}).status_code == 409

    # --- Worker App: offer, acceptance ---
    offers = _ok(api.get(f"{API}/worker/offers", headers=WORKER))
    assert offer_id in {o["id"] for o in offers["items"]}
    assert api.post(f"{API}/worker/offers/{offer_id}/accept", headers=OTHER_WORKER).status_code in (403, 404)
    _ok(api.post(f"{API}/worker/offers/{offer_id}/accept", headers=WORKER))
    assert _ok(api.get(f"{API}/worker/jobs/{job_id}", headers=WORKER))["status"] == "accepted"
    assert api.get(f"{API}/worker/jobs/{job_id}", headers=OTHER_WORKER).status_code in (403, 404)
    customer_view = _ok(api.get(f"{API}/customer/jobs/{job_id}", headers=CUSTOMER))
    assert customer_view["professional"] is not None

    # --- Worker App: execution on the service day ---
    clock.now = SERVICE_AT - timedelta(minutes=30)
    jobs = f"{API}/worker/jobs/{job_id}"
    assert _ok(api.post(f"{jobs}/start-journey", headers=WORKER))["status"] == "en_route"
    far = api.post(f"{jobs}/arrive", headers=WORKER, json={"latitude": LAT + 0.05, "longitude": LNG,
                                                           "accuracy_meters": 10})
    # Outside the arrival radius: refused (422) before any state change, so no event is recorded.
    assert far.status_code == 422, far.text
    assert far.json()["error"]["details"]["reason"] == "outside_radius"
    clock.now = SERVICE_AT
    assert _ok(api.post(f"{jobs}/arrive", headers=WORKER, json={"latitude": LAT, "longitude": LNG,
                                                               "accuracy_meters": 10}))["status"] == "arrived"
    assert _ok(api.post(f"{jobs}/confirm-scope", headers=WORKER))["status"] == "scope_confirmed"
    assert _ok(api.post(f"{jobs}/start", headers=WORKER))["status"] == "in_progress"

    # The customer cannot decide before evidence exists.
    completion = _ok(api.get(f"{API}/customer/jobs/{job_id}/completion", headers=CUSTOMER))
    assert completion["confirmation"] is None
    assert api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER,
                    json={"decision": "confirmed"}).status_code == 409

    clock.now = SERVICE_AT + timedelta(minutes=100)
    checklist = _ok(api.get(f"{jobs}/checklist", headers=WORKER))
    assert checklist["items"], "the service has a checklist"
    submitted = _ok(api.post(f"{jobs}/checklist", headers=WORKER, json={"items": [
        {"item_id": item["id"], "completed": True} for item in checklist["items"]]}))
    assert submitted["job"]["status"] == "checklist_completed"
    evidence = _ok(api.post(f"{jobs}/evidence", headers=WORKER, json={"items": [
        {"type": "before", "reference": "mock://before-1"}, {"type": "after", "reference": "mock://after-1"}]}))
    assert evidence["job"]["status"] == "evidence_submitted"

    # --- Customer App: completion view and confirmation ---
    completion = _ok(api.get(f"{API}/customer/jobs/{job_id}/completion", headers=CUSTOMER))
    assert completion["confirmation"]["can_decide"] is True
    assert api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=OTHER_CUSTOMER,
                    json={"decision": "confirmed"}).status_code == 403
    decided = _ok(api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER,
                           json={"decision": "confirmed"}))
    assert decided["completion"]["confirmation"]["can_decide"] is False
    # A repeated decision is refused, not applied twice.
    assert api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER,
                    json={"decision": "confirmed"}).status_code == 409
    assert _ok(api.get(f"{jobs}", headers=WORKER))["status"] == "quality_review"

    # --- Quality (dev-only today): final state ---
    _ok(api.post(f"{API}/dev/quality/jobs/{job_id}/review", headers=QUALITY, json={"result": "passed"}))
    assert _ok(api.get(f"{jobs}", headers=WORKER))["status"] == "completed"

    # --- Every party reads the same final state ---
    final = _ok(api.get(f"{API}/customer/jobs/{job_id}", headers=CUSTOMER))
    assert final["stage"]["code"] == "completed"
    timeline = [item["code"] for item in _ok(api.get(f"{API}/customer/jobs/{job_id}/timeline",
                                                      headers=CUSTOMER))["items"]]
    assert timeline[0] == "request_received" and timeline[-1] == "completed"
    assert timeline.index("professional_confirmed") < timeline.index("service_completed") \
        < timeline.index("you_confirmed")
    operations_job = _ok(api.get(f"{API}/dev/operations/jobs/{job_id}", headers=OPS))
    assert operations_job["status"] == "completed"
    # The complete recorded history, in order. The refused requests above (validation
    # without a territory, a second dispatch, an arrival outside the radius, an early or
    # repeated decision) and the territory assignment record no job event.
    events = _ok(api.get(f"{API}/dev/operations/jobs/{job_id}/events", headers=OPS))["items"]
    assert [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"]) for e in events] == \
        EXPECTED_HISTORY
    # The worker sees the same history.
    worker_events = _ok(api.get(f"{jobs}/events", headers=WORKER))["items"]
    assert [(e["event_type"], e["to_status"]) for e in worker_events] == \
        [(event, to_status) for event, _, to_status, _ in EXPECTED_HISTORY]
    # The worker's workload is released: the completed job no longer counts.
    capacity = _ok(api.get(f"{API}/worker/capacity", headers=WORKER))
    assert capacity["current_workload"] == 0
