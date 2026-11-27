"""Module 55C: the customer-safe booking projection.

    GET /api/v1/customer/jobs                      own bookings, customer-safe summaries
    GET /api/v1/customer/jobs/{id}                 one own booking (403 other's, 404 unknown)
    GET /api/v1/customer/jobs/{id}/timeline        customer-visible milestones only

Jobs are moved only through the existing mechanisms: Operations territory +
validation (M54), explicit dispatch (M49), the worker's offer and job routes,
and the dev customer/quality decisions. Nothing here changes a status."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.clock import get_now
from app.customers.models import Customer
from app.customers.projection import (
    PROFESSIONAL_VISIBLE, STAGE_BY_STATUS, SUPPRESSED_EVENTS, TIMELINE_MILESTONES, booking_reference,
)
from app.db.session import Database
from app.jobs.enums import JobStatus
from app.jobs.events import ActorType, JobActor, JobEventType, record_job_event
from app.jobs.models import Job
from tests.conftest import VENDOR, bearer, schedule_every_day

NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)  # 11:30 IST
CUSTOMER = bearer("dev-customer-account:cust-1001")
OTHER = bearer("dev-customer-account:cust-2001")
INACTIVE = bearer("dev-customer-account:cust-1002")
OPS = bearer("dev-operations:ops-1")
QUALITY = bearer("dev-quality:qa-1")
JOBS = "/api/v1/customer/jobs"
OPS_JOBS = "/api/v1/dev/operations/jobs"
WORKER_JOBS = "/api/v1/worker/jobs"
TERRITORY = "t-north"
BODY: dict[str, Any] = {
    "service_id": "cleaning",
    "package_name": "Deep Home Cleaning",
    "scheduled_at": "2030-01-02T10:00:00+05:30",
    "estimated_duration_minutes": 240,
    "address": "22 Brigade Road",
    "area": "Ashok Nagar",
    "latitude": 12.9716,
    "longitude": 77.6070,
    "instructions": "Ring the bell twice.",
}
AT_JOB = {"latitude": 12.9716, "longitude": 77.6070, "accuracy_meters": 10.0}
CHECKLIST = {"items": [{"item_id": f"clean-{n}", "completed": True} for n in range(1, 5)]}
EVIDENCE = {"items": [{"type": "before", "reference": "mock://1"}, {"type": "after", "reference": "mock://2"}]}

SUMMARY_FIELDS = {"id", "reference", "service_category", "package_name", "scheduled_at",
                  "estimated_duration_minutes", "address", "area", "stage", "professional", "created_at",
                  # Phase 2.4C (additive, D17): links between the customer's OWN bookings
                  # (a follow-up re-clean visit and the booking it follows up); null here.
                  "follow_up_of", "follow_up_id"}
# Anything that would reveal the workforce or the operations behind a booking.
FORBIDDEN_TEXT = ("w-1001", "9876543210", "Kumar", "vendor_worker", "workforce", "territor", TERRITORY,
                  "offer", "dispatch", "actor", "worker_id", "phone", "email", "rating", "latitude",
                  "longitude", "ops-1", "qa-1", "metadata", "from_status", "to_status", "priority",
                  "cust-1001", "customer_id")


@pytest.fixture(autouse=True)
def _setup(api: TestClient, seeded_database: Database) -> None:
    _at(api, NOW)
    with seeded_database.session_factory() as session, session.begin():
        session.add(Customer(id="cust-2001", name="Second Customer", active=True))


def _at(api: TestClient, when: datetime) -> None:
    api.app.dependency_overrides[get_now] = lambda: when  # type: ignore[attr-defined]


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


def _create(api: TestClient, key: str = "proj-booking-0001", headers: dict[str, str] = CUSTOMER) -> str:
    response = api.post(JOBS, headers={**headers, "Idempotency-Key": key}, json=BODY)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _detail(api: TestClient, job_id: str, headers: dict[str, str] = CUSTOMER) -> dict[str, Any]:
    return _ok(api.get(f"{JOBS}/{job_id}", headers=headers))


def _timeline(api: TestClient, job_id: str) -> list[dict[str, Any]]:
    return _ok(api.get(f"{JOBS}/{job_id}/timeline", headers=CUSTOMER))["items"]


def _codes(api: TestClient, job_id: str) -> list[str]:
    return [i["code"] for i in _timeline(api, job_id)]


def _status(db: Database, job_id: str) -> str:
    with db.session_factory() as session:
        return session.get(Job, job_id).status  # type: ignore[union-attr]


# --- Driving a job with the EXISTING mechanisms ---------------------------------------------------------


def _ready(api: TestClient, db: Database, job_id: str) -> None:
    """Operations: territory, coverage, validation -> READY_FOR_DISPATCH."""
    schedule_every_day(db, "w-1001", "w-2002")
    _ok(api.put(f"/api/v1/dev/operations/territories/{TERRITORY}", headers=OPS,
                json={"name": TERRITORY, "code": TERRITORY.upper(), "active": True}))
    _ok(api.put(f"{OPS_JOBS}/{job_id}/territory", headers=OPS, json={"territory_id": TERRITORY}))
    _ok(api.put(f"/api/v1/dev/operations/workers/w-1001/territories/{TERRITORY}", headers=OPS,
                json={"active": True}))
    _ok(api.post(f"{OPS_JOBS}/{job_id}/validate", headers=OPS))


def _offer(api: TestClient, job_id: str) -> str:
    body = _ok(api.post(f"/api/v1/dev/dispatch/jobs/{job_id}/offer", headers=OPS, json={"valid_for_minutes": 30}))
    assert body["offer"]["worker_id"] == "w-1001"
    return body["offer"]["id"]


def _worker(api: TestClient, job_id: str, action: str, body: Any = None) -> None:
    _ok(api.post(f"{WORKER_JOBS}/{job_id}/{action}", headers=VENDOR, json=body))


def _to(api: TestClient, db: Database, job_id: str, target: JobStatus) -> None:
    """Walks the job forward with the real routes until it is `target`."""
    steps: list[tuple[JobStatus, Any]] = [
        (JobStatus.READY_FOR_DISPATCH, lambda: _ready(api, db, job_id)),
        (JobStatus.OFFERED, lambda: _offer(api, job_id)),
        (JobStatus.ACCEPTED, lambda: _ok(api.post(
            f"/api/v1/worker/offers/{_pending_offer(api)}/accept", headers=VENDOR))),
        (JobStatus.EN_ROUTE, lambda: _worker(api, job_id, "start-journey")),
        (JobStatus.ARRIVED, lambda: _worker(api, job_id, "arrive", AT_JOB)),
        (JobStatus.SCOPE_CONFIRMED, lambda: _worker(api, job_id, "confirm-scope")),
        (JobStatus.IN_PROGRESS, lambda: _worker(api, job_id, "start")),
        (JobStatus.CHECKLIST_COMPLETED, lambda: _worker(api, job_id, "checklist", CHECKLIST)),
        (JobStatus.EVIDENCE_SUBMITTED, lambda: _worker(api, job_id, "evidence", EVIDENCE)),
        (JobStatus.QUALITY_REVIEW, lambda: _ok(api.post(
            f"/api/v1/dev/customer/jobs/{job_id}/confirmation", headers=bearer(f"dev-customer:{job_id}"),
            json={"decision": "confirmed"}))),
        (JobStatus.COMPLETED, lambda: _ok(api.post(
            f"/api/v1/dev/quality/jobs/{job_id}/review", headers=QUALITY, json={"result": "passed"}))),
    ]
    order = [s for s, _ in steps]
    current = JobStatus(_status(db, job_id))
    done = order.index(current) if current in order else -1
    for index, (status, step) in enumerate(steps):
        if index <= done:
            continue
        step()
        assert _status(db, job_id) == status.value
        if status == target:
            return
    assert _status(db, job_id) == target.value


def _pending_offer(api: TestClient) -> str:
    offers = _ok(api.get("/api/v1/worker/offers", headers=VENDOR))["items"]
    pending = [o["id"] for o in offers if o["status"] == "pending" and o["job_id"].startswith("job-") and
               o["id"] not in ("offer-1001", "offer-1003")]
    assert pending, offers
    return pending[0]


def _assert_customer_safe(payload: str) -> None:
    for text in FORBIDDEN_TEXT:
        assert text.lower() not in payload.lower(), text


# --- 1-4. Ownership ---------------------------------------------------------------------------------------


def test_list_returns_only_the_customers_own_bookings_as_safe_summaries(api: TestClient) -> None:
    mine = _create(api)
    theirs = _create(api, key="proj-booking-other", headers=OTHER)

    page = _ok(api.get(JOBS, headers=CUSTOMER))
    assert [b["id"] for b in page["items"]] == [mine]  # seeded legacy jobs have no customer
    assert (page["limit"], page["offset"], page["total"], page["has_more"]) == (20, 0, 1, False)
    summary = page["items"][0]
    assert set(summary) == SUMMARY_FIELDS
    assert summary["reference"] == booking_reference(mine)
    assert (summary["service_category"], summary["package_name"], summary["estimated_duration_minutes"],
            summary["address"], summary["area"]) == ("Cleaning", "Deep Home Cleaning", 240, "22 Brigade Road",
                                                     "Ashok Nagar")
    assert summary["scheduled_at"] == "2030-01-02T04:30:00+00:00"
    assert [b["id"] for b in _ok(api.get(JOBS, headers=OTHER))["items"]] == [theirs]


def test_list_pagination_is_the_module_54_behaviour(api: TestClient) -> None:
    ids = [_create(api, key=f"proj-page-{n:04d}") for n in range(3)]
    page = _ok(api.get(f"{JOBS}?limit=2&offset=1", headers=CUSTOMER))
    assert (page["limit"], page["offset"], page["total"], page["has_more"], len(page["items"])) == (2, 1, 3, False, 2)
    assert set(b["id"] for b in _ok(api.get(JOBS, headers=CUSTOMER))["items"]) == set(ids)
    assert api.get(f"{JOBS}?limit=51", headers=CUSTOMER).status_code == 422


def test_detail_and_timeline_return_only_an_owned_booking(api: TestClient) -> None:
    job_id = _create(api)
    detail = _detail(api, job_id)
    assert set(detail) == SUMMARY_FIELDS | {"instructions"}
    assert detail["instructions"] == "Ring the bell twice."
    assert _codes(api, job_id) == ["request_received"]


@pytest.mark.parametrize("suffix", ["", "/timeline"])
def test_another_customers_booking_is_denied(api: TestClient, suffix: str) -> None:
    job_id = _create(api)
    denied = api.get(f"{JOBS}/{job_id}{suffix}", headers=OTHER)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"
    assert job_id not in [b["id"] for b in _ok(api.get(JOBS, headers=OTHER))["items"]]
    # A job no customer owns (legacy/dev seed) is denied the same way; unknown is 404.
    assert api.get(f"{JOBS}/job-1001{suffix}", headers=CUSTOMER).status_code == 403
    assert api.get(f"{JOBS}/job-unknown{suffix}", headers=CUSTOMER).status_code == 404


@pytest.mark.parametrize(("headers", "status"), [
    ({}, 401), (bearer("dev-customer-account:cust-9999"), 401), (INACTIVE, 403), (OPS, 403), (VENDOR, 403),
    (bearer("dev-customer:job-1001"), 403),
])
@pytest.mark.parametrize("path", ["", "/job-1001", "/job-1001/timeline"])
def test_only_an_active_customer_account_may_read(api: TestClient, headers: dict[str, str], status: int,
                                                  path: str) -> None:
    assert api.get(f"{JOBS}{path}", headers=headers).status_code == status


# --- 5-7. Timeline: suppression, no internals, deterministic order ------------------------------------------


def test_every_event_type_is_either_a_milestone_or_suppressed() -> None:
    assert set(TIMELINE_MILESTONES) | SUPPRESSED_EVENTS == set(JobEventType)
    assert not set(TIMELINE_MILESTONES) & SUPPRESSED_EVENTS
    assert set(STAGE_BY_STATUS) == set(JobStatus)


def test_the_timeline_suppresses_operational_events_and_exposes_no_internal_data(
        api: TestClient, seeded_database: Database) -> None:
    job_id = _create(api)
    _to(api, seeded_database, job_id, JobStatus.OFFERED)
    # An offer rejection and a re-queue are operations, never customer milestones.
    offer_id = _pending_offer(api)
    _ok(api.post(f"/api/v1/worker/offers/{offer_id}/reject", headers=VENDOR, json={"reason": "Too far"}))
    assert _status(seeded_database, job_id) == "ready_for_dispatch"

    # offered, offer_rejected and dispatch_reopened are all in the history; none is a milestone.
    response = api.get(f"{JOBS}/{job_id}/timeline", headers=CUSTOMER)
    items = _ok(response)["items"]
    assert [i["code"] for i in items] == ["request_received", "request_reviewed", "finding_professional"]
    assert _detail(api, job_id)["stage"]["code"] == "finding_professional"
    for item in items:
        assert set(item) == {"code", "label", "description", "occurred_at"}
    _assert_customer_safe(response.text)
    assert "Too far" not in response.text


def test_timeline_order_is_the_event_history_order_even_with_equal_timestamps(
        api: TestClient, seeded_database: Database) -> None:
    job_id = _create(api)
    _ready(api, seeded_database, job_id)  # validated + dispatch_ready share one timestamp
    items = _timeline(api, job_id)
    assert [i["code"] for i in items] == ["request_received", "request_reviewed", "finding_professional"]
    assert items[1]["occurred_at"] == items[2]["occurred_at"]
    # An event recorded with an EARLIER timestamp later is placed by its time.
    with seeded_database.session_factory() as session, session.begin():
        record_job_event(session, job_id=job_id, event_type=JobEventType.QUALITY_PASSED,
                         actor=JobActor(ActorType.SYSTEM), now=NOW - timedelta(days=1))
    codes = _codes(api, job_id)
    assert codes[0] == "completed" and codes[1:] == ["request_received", "request_reviewed", "finding_professional"]
    assert _codes(api, job_id) == codes  # repeatable


# --- 8-16. Stage projection and professional visibility ------------------------------------------------------


STAGES = [
    (JobStatus.REQUESTED, "request_received", "Request received"),
    (JobStatus.READY_FOR_DISPATCH, "finding_professional", "Finding your professional"),
    (JobStatus.OFFERED, "finding_professional", "Finding your professional"),
    (JobStatus.ACCEPTED, "professional_confirmed", "Professional confirmed"),
    (JobStatus.EN_ROUTE, "on_the_way", "On the way"),
    (JobStatus.ARRIVED, "arrived", "Arrived"),
    (JobStatus.IN_PROGRESS, "in_progress", "Service in progress"),
    (JobStatus.EVIDENCE_SUBMITTED, "awaiting_confirmation", "Awaiting your confirmation"),
    (JobStatus.QUALITY_REVIEW, "quality_check", "Final quality check"),
    (JobStatus.COMPLETED, "completed", "Completed"),
]


@pytest.mark.parametrize(("status", "code", "label"), STAGES, ids=[s.value for s, _, _ in STAGES])
def test_stage_and_professional_projection(api: TestClient, seeded_database: Database, status: JobStatus,
                                           code: str, label: str) -> None:
    job_id = _create(api)
    if status != JobStatus.REQUESTED:
        _to(api, seeded_database, job_id, status)
    assert _status(seeded_database, job_id) == status.value

    detail_response = api.get(f"{JOBS}/{job_id}", headers=CUSTOMER)
    detail = _ok(detail_response)
    summary = next(b for b in _ok(api.get(JOBS, headers=CUSTOMER))["items"] if b["id"] == job_id)
    for view in (detail, summary):
        assert (view["stage"]["code"], view["stage"]["label"]) == (code, label)
        assert view["stage"]["description"]
        if status in PROFESSIONAL_VISIBLE:
            # T-M2b (E-56): the verified badge (Ravi was not onboarded through the gates: not verified) and the photo URL
            # (detail only, and only with a verified KYC photo: none here)
            assert view["professional"] == {"first_name": "Ravi", "service_category": "Cleaning", "verified": False,
                                            "photo_url": None}
        else:
            assert view["professional"] is None  # OFFERED never reveals the offered worker
    assert "status" not in detail
    _assert_customer_safe(detail_response.text)
    _assert_customer_safe(api.get(f"{JOBS}/{job_id}/timeline", headers=CUSTOMER).text)


def test_a_completed_booking_has_the_full_customer_timeline(api: TestClient, seeded_database: Database) -> None:
    job_id = _create(api)
    _to(api, seeded_database, job_id, JobStatus.COMPLETED)
    assert _codes(api, job_id) == [
        "request_received", "request_reviewed", "finding_professional", "professional_confirmed", "on_the_way",
        "arrived", "service_started", "service_completed", "you_confirmed", "quality_check", "completed"]


# --- 17. Module 54 / 55B unchanged ---------------------------------------------------------------------------


def test_the_module_54_dev_routes_keep_their_contract(api: TestClient) -> None:
    job_id = _create(api)
    dev = _ok(api.get(f"/api/v1/dev/customer/jobs/{job_id}", headers=CUSTOMER))
    assert dev["status"] == "requested" and "stage" not in dev
    assert [j["id"] for j in _ok(api.get("/api/v1/dev/customer/jobs", headers=CUSTOMER))["items"]] == [job_id]
