"""Module 24: job event history. Every authoritative transition writes
exactly one event, atomically with the status change; failures write none."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.identity import AuthenticatedWorker, WorkforceType
from app.core.clock import get_now
from app.core.errors import ApiError, ErrorCode
from app.db.session import Database
from app.jobs import transitions
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.jobs.transitions import transition_job
from tests.conftest import EMPLOYEE, VENDOR, bearer

# Module 39: accepting the seeded pre-assigned jobs needs a covering schedule.
pytestmark = pytest.mark.usefixtures("scheduled_seed_workers")

JOBS = "/api/v1/worker/jobs"
OFFERS = "/api/v1/worker/offers"
JOB = "job-1001"
EVENTS = f"{JOBS}/{JOB}/events"
AT_JOB = {"latitude": 12.9352, "longitude": 77.6245, "accuracy_meters": 12.0}
CHECKLIST = {"items": [{"item_id": f"clean-{n}", "completed": True} for n in range(1, 5)]}
EVIDENCE = {"items": [{"type": "before", "reference": "mock://1"}, {"type": "after", "reference": "mock://2"}]}
CUSTOMER = bearer(f"dev-customer:{JOB}")
QUALITY = bearer("dev-quality:qa-1")
CONFIRM = f"/api/v1/dev/customer/jobs/{JOB}/confirmation"
REVIEW = f"/api/v1/dev/quality/jobs/{JOB}/review"
FIXED = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def _set_status(db: Database, status: JobStatus, job_id: str = JOB) -> None:
    with db.session_factory() as session, session.begin():
        session.get(Job, job_id).status = status.value  # type: ignore[union-attr]


def _status(db: Database, job_id: str = JOB) -> str:
    with db.session_factory() as session:
        return session.get(Job, job_id).status  # type: ignore[union-attr]


def _event_count(db: Database) -> int:
    with db.session_factory() as session:
        return session.scalar(select(func.count()).select_from(JobEvent)) or 0


def _summary(api: TestClient) -> list[tuple[Any, ...]]:
    items = api.get(EVENTS, headers=VENDOR).json()["items"]
    return [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"], e["actor_id"]) for e in items]


@pytest.fixture
def fixed_clock(api: TestClient) -> datetime:
    api.app.dependency_overrides[get_now] = lambda: FIXED  # type: ignore[attr-defined]
    return FIXED


def _to_quality_review(api: TestClient) -> None:
    for action, body in [("accept", None), ("start-journey", None), ("arrive", AT_JOB),
                         ("confirm-scope", None), ("start", None), ("checklist", CHECKLIST),
                         ("evidence", EVIDENCE)]:
        assert api.post(f"{JOBS}/{JOB}/{action}", headers=VENDOR, json=body).status_code == 200, action
    assert api.post(CONFIRM, headers=CUSTOMER, json={"decision": "confirmed"}).status_code == 200


WORKER_STEPS = [
    ("accepted", "offered", "accepted", "worker", "w-1001"),
    ("journey_started", "accepted", "en_route", "worker", "w-1001"),
    ("arrived", "en_route", "arrived", "worker", "w-1001"),
    ("scope_confirmed", "arrived", "scope_confirmed", "worker", "w-1001"),
    ("started", "scope_confirmed", "in_progress", "worker", "w-1001"),
    ("checklist_completed", "in_progress", "checklist_completed", "worker", "w-1001"),
    ("evidence_submitted", "checklist_completed", "evidence_submitted", "worker", "w-1001"),
    ("customer_confirmed", "evidence_submitted", "customer_confirmation", "customer", None),
    ("quality_review_started", "customer_confirmation", "quality_review", "system", None),
]


def test_every_transition_to_completed_records_one_event(api: TestClient, seeded_database: Database,
                                                          fixed_clock: datetime) -> None:
    assert api.get(EVENTS, headers=VENDOR).json() == {"items": []}
    _to_quality_review(api)
    assert api.post(REVIEW, headers=QUALITY, json={"result": "passed"}).status_code == 200

    assert _summary(api) == [
        *WORKER_STEPS,
        ("quality_passed", "quality_review", "completed", "quality_reviewer", "qa-1"),
    ]
    items = api.get(EVENTS, headers=VENDOR).json()["items"]
    assert all(datetime.fromisoformat(e["created_at"]) == fixed_clock for e in items)
    assert all(e["job_id"] == JOB for e in items)
    # Identical timestamps: insertion order is the tie-breaker.
    assert [e["id"] for e in items] == sorted(e["id"] for e in items)
    assert _event_count(seeded_database) == 10


def test_quality_failure_event_carries_reason_and_issue(api: TestClient) -> None:
    _to_quality_review(api)
    response = api.post(REVIEW, headers=QUALITY, json={"result": "failed", "reason": "Streaks on windows"})
    issue_id = response.json()["issue"]["id"]
    last = api.get(EVENTS, headers=VENDOR).json()["items"][-1]
    assert (last["event_type"], last["from_status"], last["to_status"]) == (
        "quality_failed", "quality_review", "re_clean_required")
    assert (last["actor_type"], last["actor_id"]) == ("quality_reviewer", "qa-1")
    assert last["metadata"] == {"reason": "Streaks on windows", "issue_id": issue_id}


def test_metadata_is_minimal_context(api: TestClient) -> None:
    _to_quality_review(api)
    by_type = {e["event_type"]: e["metadata"] for e in api.get(EVENTS, headers=VENDOR).json()["items"]}
    # T-M2b: the arrival event also records the distance to the booking (always within the 150 m radius)
    assert {k: v for k, v in by_type["arrived"].items() if k != "distance_m"} == AT_JOB
    assert 0 <= by_type["arrived"]["distance_m"] <= 150
    assert by_type["checklist_completed"] == {"completed_items": ["clean-1", "clean-2", "clean-3", "clean-4"]}
    # Counts and types only — never the references themselves.
    assert by_type["evidence_submitted"] == {"evidence_count": 2, "evidence_types": ["after", "before"]}
    assert by_type["started"] is None and by_type["customer_confirmed"] is None


def test_offer_acceptance_records_the_job_acceptance(api: TestClient, seeded_database: Database) -> None:
    assert api.post(f"{OFFERS}/offer-1001/accept", headers=VENDOR).status_code == 200
    [event] = api.get(EVENTS, headers=VENDOR).json()["items"]
    assert (event["event_type"], event["from_status"], event["to_status"], event["actor_type"]) == (
        "accepted", "offered", "accepted", "worker")
    assert event["metadata"] == {"offer_id": "offer-1001"}


def test_assigned_job_accept_and_employee_history(api: TestClient) -> None:
    assert api.post(f"{JOBS}/job-1002/accept", headers=EMPLOYEE).status_code == 200
    [event] = api.get(f"{JOBS}/job-1002/events", headers=EMPLOYEE).json()["items"]
    assert (event["from_status"], event["to_status"], event["actor_id"]) == ("assigned", "accepted", "w-2002")


def test_non_status_events_offer_reject_and_customer_decline(api: TestClient, seeded_database: Database) -> None:
    assert api.post(f"{OFFERS}/offer-1001/reject", headers=VENDOR, json={"reason": "Too far"}).status_code == 200
    _set_status(seeded_database, JobStatus.IN_PROGRESS)
    api.post(f"{JOBS}/{JOB}/checklist", headers=VENDOR, json=CHECKLIST)
    api.post(f"{JOBS}/{JOB}/evidence", headers=VENDOR, json=EVIDENCE)
    api.post(CONFIRM, headers=CUSTOMER, json={"decision": "declined", "reason": "Missed a window"})

    items = api.get(EVENTS, headers=VENDOR).json()["items"]
    rejected, declined = items[0], items[-1]
    assert (rejected["event_type"], rejected["from_status"], rejected["to_status"]) == ("offer_rejected", None, None)
    assert rejected["metadata"] == {"offer_id": "offer-1001", "reason": "Too far"}
    assert (declined["event_type"], declined["actor_type"], declined["to_status"]) == (
        "customer_declined", "customer", None)
    assert declined["metadata"] == {"reason": "Missed a window"}
    assert _status(seeded_database) == "evidence_submitted"


# --- Failures write nothing ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "url", "headers", "body"),
    [
        (JobStatus.OFFERED, f"{JOBS}/{JOB}/start", VENDOR, None),  # invalid transition
        (JobStatus.ACCEPTED, f"{JOBS}/{JOB}/accept", VENDOR, None),  # no double accept
        (JobStatus.EN_ROUTE, f"{JOBS}/{JOB}/arrive", VENDOR, {**AT_JOB, "latitude": 13.5}),  # outside radius
        (JobStatus.IN_PROGRESS, f"{JOBS}/{JOB}/checklist", VENDOR, {"items": CHECKLIST["items"][:2]}),
        (JobStatus.CHECKLIST_COMPLETED, f"{JOBS}/{JOB}/evidence", VENDOR, EVIDENCE),  # no stored checklist
        (JobStatus.ACCEPTED, f"{JOBS}/{JOB}/start-journey", {}, None),  # no token
        (JobStatus.ACCEPTED, f"{JOBS}/{JOB}/start-journey", EMPLOYEE, None),  # another worker
        (JobStatus.EVIDENCE_SUBMITTED, CONFIRM, VENDOR, {"decision": "confirmed"}),  # worker isn't the customer
        (JobStatus.QUALITY_REVIEW, REVIEW, CUSTOMER, {"result": "passed"}),  # wrong principal
        (JobStatus.QUALITY_REVIEW, REVIEW, QUALITY, {"result": "failed"}),  # reason required
        (JobStatus.QUALITY_REVIEW, REVIEW, QUALITY, {"result": "passed"}),  # no pending review exists
        (JobStatus.EN_ROUTE, f"{JOBS}/job-9999/arrive", VENDOR, AT_JOB),  # unknown job
    ],
)
def test_failed_operations_create_no_event(api: TestClient, seeded_database: Database, status: JobStatus,
                                           url: str, headers: dict[str, str], body: object) -> None:
    _set_status(seeded_database, status)
    response = api.post(url, headers=headers, json=body)
    assert response.status_code in (401, 403, 404, 409, 422), response.text
    assert _status(seeded_database) == status.value
    assert _event_count(seeded_database) == 0


def test_event_write_failure_rolls_back_the_status_change(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("event store down")

    monkeypatch.setattr(transitions, "record_job_event", broken)
    _set_status(seeded_database, JobStatus.ACCEPTED)
    assert api.post(f"{JOBS}/{JOB}/start-journey", headers=VENDOR).status_code == 500
    assert _status(seeded_database) == "accepted"
    assert _event_count(seeded_database) == 0


def test_status_failure_after_event_rolls_back_the_event(
    api: TestClient, seeded_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Customer confirmation is two guarded steps; if the second refuses,
    the first step's status change and event are undone too."""
    _to_quality_review(api)  # produces the review; reset to retry the confirm
    before = _event_count(seeded_database)
    real = transitions.compare_and_set

    def second_step_loses(db, job, **kwargs):  # type: ignore[no-untyped-def]
        if kwargs["target"] == JobStatus.QUALITY_REVIEW:
            raise ApiError(ErrorCode.CONFLICT, "raced")
        return real(db, job, **kwargs)

    from app.jobs import completion
    from app.jobs.completion_models import CustomerConfirmation, QualityReview

    with seeded_database.session_factory() as session, session.begin():
        session.query(QualityReview).delete()
        session.query(CustomerConfirmation).update({"status": "pending", "decided_at": None})
        session.get(Job, JOB).status = "evidence_submitted"  # type: ignore[union-attr]
    monkeypatch.setattr(completion, "compare_and_set", second_step_loses)
    assert api.post(CONFIRM, headers=CUSTOMER, json={"decision": "confirmed"}).status_code == 409
    assert _status(seeded_database) == "evidence_submitted"
    assert _event_count(seeded_database) == before


def test_stale_transition_writes_no_event(seeded_database: Database) -> None:
    worker = AuthenticatedWorker(worker_id="w-1001", workforce_type=WorkforceType.VENDOR_WORKER)

    def someone_else_wins(_job: Job) -> dict[str, object]:
        _set_status(seeded_database, JobStatus.ACCEPTED)
        return {}

    with seeded_database.session_factory() as session:
        with pytest.raises(ApiError) as raised:
            transition_job(session, job_id=JOB, worker=worker, target=JobStatus.ACCEPTED,
                           now=datetime.now(UTC) + timedelta(seconds=1), validate=someone_else_wins)
        session.rollback()
    assert raised.value.code == ErrorCode.CONFLICT
    assert _event_count(seeded_database) == 0


def test_replayed_request_records_only_once(api: TestClient, seeded_database: Database) -> None:
    _set_status(seeded_database, JobStatus.ACCEPTED)
    assert api.post(f"{JOBS}/{JOB}/start-journey", headers=VENDOR).status_code == 200
    assert api.post(f"{JOBS}/{JOB}/start-journey", headers=VENDOR).status_code == 409
    assert _event_count(seeded_database) == 1


# --- Read endpoint ------------------------------------------------------------


def test_events_endpoint_auth_ownership_and_unknown_job(api: TestClient) -> None:
    assert api.get(EVENTS).status_code == 401
    assert api.get(EVENTS, headers=CUSTOMER).status_code == 401
    response = api.get(EVENTS, headers=EMPLOYEE)
    assert response.status_code == 403 and response.json()["error"]["code"] == "forbidden"
    assert api.get(f"{JOBS}/job-9999/events", headers=VENDOR).status_code == 404


def test_events_are_read_only(api: TestClient) -> None:
    for method in ("post", "put", "patch", "delete"):
        assert getattr(api, method)(EVENTS, headers=VENDOR).status_code == 405


def test_history_is_chronological_then_by_insertion(api: TestClient, seeded_database: Database) -> None:
    t0 = datetime(2030, 1, 1, tzinfo=UTC)
    with seeded_database.session_factory() as session, session.begin():
        # Inserted out of time order, and two sharing a timestamp.
        for event_type, at in [("journey_started", t0 + timedelta(minutes=5)), ("accepted", t0),
                               ("arrived", t0 + timedelta(minutes=9)), ("scope_confirmed", t0 + timedelta(minutes=9))]:
            session.add(JobEvent(job_id=JOB, event_type=event_type, actor_type="system", created_at=at))
    assert [e[0] for e in _summary(api)] == ["accepted", "journey_started", "arrived", "scope_confirmed"]
