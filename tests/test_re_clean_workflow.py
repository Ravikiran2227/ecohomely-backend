"""Phase 2.4C: the Operations-controlled re-clean workflow (a linked
follow-up job), driven through the REAL HTTP routes of every party.

A booking is driven to a failed quality review exactly as in
`test_e2e_booking_lifecycle.py`; then Operations create the follow-up, dispatch
it explicitly, the worker performs it, the customer confirms and the
reviewer decides. Covered: creation, idempotency, authorization, every
refusal (each writing nothing), the evidence gate with the DEFAULT verifier
(nothing verifiable) and with an explicitly injected TEST verifier, repeated
failure and chain resolution, exact event sequences, the original job's
immutability, the read fields of every client and the unresolved-issue
summary, concurrency and atomic rollback.

Always runs on file-backed SQLite; also on PostgreSQL when
`ECOHOMELY_TEST_POSTGRES_URL` points at a DISPOSABLE database (its schema is
dropped and recreated)."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.customers.models import Customer
from app.db.base import Base
from app.db.session import Database
from app.jobs.completion_models import JobEvidence, QualityIssue
from app.jobs.events import JobEvent, JobEventType
from app.jobs.models import Job
from app.main import create_app
from app.reclean import chain as chain_module
from app.reclean import service as service_module
from app.territories.models import ServiceTerritory
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.disposable_db import assert_disposable, disposable_postgres_url

PG_URL = disposable_postgres_url()

API = "/api/v1"
OPS = bearer("dev-operations:ops-e2e")
QUALITY = bearer("dev-quality:qa-e2e")
OTHER_QUALITY = bearer("dev-quality:qa-other")
CUSTOMER = bearer("dev-customer-account:cust-e2e")
WORKER_ID, OTHER_WORKER_ID = "w-e2e", "w-other"
WORKER = bearer(f"dev:{WORKER_ID}:employee")
OTHER_WORKER = bearer(f"dev:{OTHER_WORKER_ID}:employee")
TERRITORY = "terr-e2e"

BOOKED_AT = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
SERVICE_AT = datetime(2030, 1, 3, 4, 30, tzinfo=UTC)        # Thu 10:00 IST
RE_CLEAN_AT = datetime(2030, 1, 4, 4, 30, tzinfo=UTC)       # Fri 10:00 IST
SECOND_RE_CLEAN_AT = datetime(2030, 1, 5, 4, 30, tzinfo=UTC)
LAT, LNG = 12.9716, 77.5946
REVIEWER_REASON = "Mirror streaked; tiles not descaled."  # internal: never shown to the customer

BOOKING = {
    "service_id": "cleaning", "package_name": "Deep Home Cleaning", "scheduled_at": "2030-01-03T10:00:00+05:30",
    "estimated_duration_minutes": 120, "address": "1 Test Street", "area": "Indiranagar",
    "latitude": LAT, "longitude": LNG, "instructions": "Ring twice.",
}

FIRST_VISIT = [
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
]
FAILED = ("quality_failed", "quality_review", "re_clean_required", "quality_reviewer")
# A follow-up enters the queue through the existing steps, all by the system (Operations' request).
FOLLOW_UP_QUEUED = [
    ("requested", None, "requested", "system"),
    ("validated", "requested", "validated", "system"),
    ("dispatch_ready", "validated", "ready_for_dispatch", "system"),
]
FOLLOW_UP_VISIT = FIRST_VISIT[3:11] + [FIRST_VISIT[11], FIRST_VISIT[12]]


class StoredEvidenceVerifier:
    """TEST ONLY: stands in for a future verifier backed by evidence storage.
    Accepts `store://` references; `mock://` is refused before it is asked."""

    verifies_real_evidence = True

    def __init__(self) -> None:
        self.asked: list[str] = []

    def is_verifiable(self, evidence: JobEvidence) -> bool:
        self.asked.append(evidence.reference)
        return evidence.reference.startswith("store://")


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
        session.add(Customer(id="cust-e2e", name="E2E Customer", active=True))


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 're_clean.db'}")
    _schema(db)
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


AppFactory = Callable[..., TestClient]


@pytest.fixture
def make_api(database: Database, clock: Clock) -> Iterator[AppFactory]:
    clients: list[TestClient] = []

    def make(*, enabled: bool = True, verifier: Any = None) -> TestClient:
        app = create_app(make_settings(re_clean_workflow_enabled=enabled), database=database,
                         auth_provider=DevTokenAuthProvider(), actor_provider=DevActorAuthProvider(),
                         evidence_verifier=verifier)
        app.dependency_overrides[get_now] = lambda: clock.now
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def api(make_api: AppFactory) -> TestClient:
    """Workflow enabled, DEFAULT evidence verifier (nothing is verifiable)."""
    return make_api()


# --- Helpers -------------------------------------------------------------------------------------------------


def _ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, f"{response.request.method} {response.request.url}: " \
                                           f"{response.status_code} {response.text}"
    return response.json()


def _refused(response: Any, status: int, reason: str | None = None) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    if reason is not None:
        assert error["details"]["reason"] == reason, error
    return error


def _prepare_operations(api: TestClient) -> None:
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


def _dispatch_and_accept(api: TestClient, job_id: str, worker_id: str, headers: dict[str, str]) -> None:
    dispatched = _ok(api.post(f"{API}/dev/dispatch/jobs/{job_id}/offer", headers=OPS,
                              json={"valid_for_minutes": 30, "worker_id": worker_id}))
    _ok(api.post(f"{API}/worker/offers/{dispatched['offer']['id']}/accept", headers=headers))


def _visit(api: TestClient, clock: Clock, job_id: str, headers: dict[str, str], at: datetime,
           references: tuple[str, str]) -> None:
    """The worker's visit through evidence, then the customer's confirmation."""
    jobs = f"{API}/worker/jobs/{job_id}"
    clock.now = at - timedelta(minutes=30)
    _ok(api.post(f"{jobs}/start-journey", headers=headers))
    clock.now = at
    _ok(api.post(f"{jobs}/arrive", headers=headers, json={"latitude": LAT, "longitude": LNG, "accuracy_meters": 10}))
    _ok(api.post(f"{jobs}/confirm-scope", headers=headers))
    _ok(api.post(f"{jobs}/start", headers=headers))
    clock.now = at + timedelta(minutes=100)
    checklist = _ok(api.get(f"{jobs}/checklist", headers=headers))
    _ok(api.post(f"{jobs}/checklist", headers=headers, json={"items": [
        {"item_id": item["id"], "completed": True} for item in checklist["items"]]}))
    _ok(api.post(f"{jobs}/evidence", headers=headers, json={"items": [
        {"type": "before", "reference": references[0]}, {"type": "after", "reference": references[1]}]}))
    _ok(api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER, json={"decision": "confirmed"}))


def _fail(api: TestClient, job_id: str, reason: str = REVIEWER_REASON) -> str:
    decided = _ok(api.post(f"{API}/dev/quality/jobs/{job_id}/review", headers=QUALITY,
                           json={"result": "failed", "reason": reason}))
    return decided["issue"]["id"]


def _failed_booking(api: TestClient, clock: Clock) -> tuple[str, str]:
    """A customer booking whose first visit failed quality review: (job id, OPEN issue id)."""
    _ok(api.post(f"{API}/customer/session", headers=CUSTOMER, json={}))
    job_id = _ok(api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "re-clean-0001"},
                          json=BOOKING), 201)["id"]
    _prepare_operations(api)
    _ok(api.put(f"{API}/dev/operations/jobs/{job_id}/territory", headers=OPS, json={"territory_id": TERRITORY}))
    _ok(api.post(f"{API}/dev/operations/jobs/{job_id}/validate", headers=OPS))
    _dispatch_and_accept(api, job_id, WORKER_ID, WORKER)
    _visit(api, clock, job_id, WORKER, SERVICE_AT, ("mock://before-1", "mock://after-1"))
    return job_id, _fail(api, job_id)


def _re_clean(api: TestClient, job_id: str, issue_id: str, at: datetime = RE_CLEAN_AT, **extra: Any) -> Any:
    return api.post(f"{API}/dev/operations/jobs/{job_id}/re-clean", headers=OPS,
                    json={"issue_id": issue_id, "scheduled_at": at.isoformat(), **extra})


def _history(api: TestClient, job_id: str) -> list[tuple[Any, ...]]:
    events = _ok(api.get(f"{API}/dev/operations/jobs/{job_id}/events", headers=OPS))["items"]
    return [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"]) for e in events]


def _events(api: TestClient, job_id: str) -> list[dict[str, Any]]:
    return _ok(api.get(f"{API}/dev/operations/jobs/{job_id}/events", headers=OPS))["items"]


def _issue(database: Database, issue_id: str) -> QualityIssue:
    with database.session_factory() as session:
        issue = session.get(QualityIssue, issue_id)
        assert issue is not None
        return issue


def _summary(api: TestClient) -> dict[str, int]:
    return _ok(api.get(f"{API}/dev/operations/quality-issues/summary", headers=OPS))


def _state(database: Database) -> tuple[Any, ...]:
    """Everything a refused or rolled-back create/decision must leave unchanged."""
    with database.session_factory() as session:
        return (
            tuple(session.execute(select(Job.id, Job.status, Job.assigned_worker_id, Job.re_clean_of_job_id)
                                  .order_by(Job.id)).all()),
            tuple(session.execute(select(QualityIssue.id, QualityIssue.status).order_by(QualityIssue.id)).all()),
            session.scalar(select(func.count()).select_from(JobEvent)),
        )


def _job_row(database: Database, job_id: str) -> dict[str, Any]:
    with database.session_factory() as session:
        job = session.get(Job, job_id)
        assert job is not None
        return {column.name: getattr(job, column.key) for column in Job.__table__.columns}


# --- The full chain ------------------------------------------------------------------------------------------


def test_re_clean_passes_with_a_verifier_of_real_evidence_and_resolves_the_issue(
        make_api: AppFactory, database: Database, clock: Clock) -> None:
    verifier = StoredEvidenceVerifier()
    api = make_api(verifier=verifier)
    original, issue = _failed_booking(api, clock)
    assert _summary(api) == {"open": 1, "in_progress": 0, "unresolved": 1}
    before = _job_row(database, original)
    original_history = _history(api, original)
    assert original_history == [*FIRST_VISIT, FAILED]

    # --- Operations: create (one transaction: validated, queued, issue IN_PROGRESS) ---
    created = _ok(_re_clean(api, original, issue), 201)
    follow_up = created["id"]
    assert created["status"] == "ready_for_dispatch"
    assert created["assigned_worker_id"] is None
    assert created["re_clean_of_job_id"] == original and created["re_clean_issue_id"] == issue
    assert created["follow_up_job_ids"] == []
    for copied in ("customer_name", "service_category", "package_name", "instructions", "address", "area",
                   "latitude", "longitude", "estimated_duration_minutes", "priority", "territory_id"):
        assert created[copied] == _ok(api.get(f"{API}/dev/operations/jobs/{original}", headers=OPS))[copied], copied
    assert _history(api, follow_up) == FOLLOW_UP_QUEUED
    queued = _events(api, follow_up)
    assert queued[0]["metadata"] == {"requested_by": "ops-e2e", "re_clean_of_job_id": original, "issue_id": issue}
    assert _issue(database, issue).status == "in_progress"
    assert _summary(api) == {"open": 0, "in_progress": 1, "unresolved": 1}

    # Never dispatched automatically: no offer exists; it waits in the existing Dispatch Queue.
    assert _ok(api.get(f"{API}/dev/operations/offers", headers=OPS, params={"job_id": follow_up}))["total"] == 0
    queue = _ok(api.get(f"{API}/dev/operations/jobs", headers=OPS, params={"status": "ready_for_dispatch"}))
    assert [j["id"] for j in queue["items"]] == [follow_up]

    # Idempotent: the same request again answers the same follow-up (200) and writes nothing.
    state = _state(database)
    assert _ok(_re_clean(api, original, issue), 200)["id"] == follow_up
    assert _state(database) == state

    # --- Operations dispatch explicitly; the ORIGINAL worker may take it (D13) ---
    context = _ok(api.get(f"{API}/dev/operations/jobs/{follow_up}/dispatch-context", headers=OPS))
    candidate = next(c for c in context["candidates"] if c["worker_id"] == WORKER_ID)
    assert candidate["exclusion_reasons"] == []
    _dispatch_and_accept(api, follow_up, WORKER_ID, WORKER)
    assert _ok(api.get(f"{API}/worker/capacity", headers=WORKER))["current_workload"] == 1  # only the follow-up
    mine = {j["id"]: j for j in _ok(api.get(f"{API}/worker/jobs", headers=WORKER))["items"]}
    assert mine[follow_up]["re_clean_of_job_id"] == original and mine[original]["re_clean_of_job_id"] is None

    # --- Its own visit, evidence and customer confirmation (D14) ---
    _visit(api, clock, follow_up, WORKER, RE_CLEAN_AT, ("store://jobs/f/before.jpg", "store://jobs/f/after.jpg"))
    packet = _ok(api.get(f"{API}/dev/quality/jobs/{follow_up}", headers=QUALITY))
    assert packet["job"]["re_clean_of_job_id"] == original
    assert [step["job_id"] for step in packet["re_clean_history"]] == [original]
    earlier = packet["re_clean_history"][0]
    assert earlier["review"]["status"] == "failed" and earlier["issues"][0]["description"] == REVIEWER_REASON
    assert {e["reference"] for e in earlier["evidence"]} == {"mock://before-1", "mock://after-1"}
    assert "customer_name" not in packet["job"] and "address" not in packet["job"]  # still redacted

    # --- Quality: pass (verifiable evidence) ---
    passed = _ok(api.post(f"{API}/dev/quality/jobs/{follow_up}/review", headers=QUALITY, json={"result": "passed"}))
    assert passed["job"]["status"] == "completed"
    assert set(verifier.asked) == {"store://jobs/f/before.jpg", "store://jobs/f/after.jpg"}
    resolved = _issue(database, issue)
    assert resolved.status == "resolved" and resolved.resolution_note == f"Re-cleaned by job {follow_up}."
    assert resolved.resolved_at is not None
    assert _summary(api) == {"open": 0, "in_progress": 0, "unresolved": 0}

    # --- Exact histories; the original is unchanged apart from two appended events ---
    assert _history(api, follow_up) == [*FOLLOW_UP_QUEUED, *FOLLOW_UP_VISIT,
                                        ("quality_passed", "quality_review", "completed", "quality_reviewer")]
    appended = _events(api, original)[len(original_history):]
    assert [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"]) for e in appended] == [
        ("re_clean_created", None, None, "system"), ("re_clean_resolved", None, None, "quality_reviewer")]
    assert appended[0]["metadata"] == {"follow_up_job_id": follow_up, "issue_id": issue, "requested_by": "ops-e2e"}
    assert appended[1]["metadata"] == {"follow_up_job_id": follow_up, "resolved_issue_ids": [issue]}
    assert _history(api, original)[:len(original_history)] == original_history
    assert _job_row(database, original) == before  # status RE_CLEAN_REQUIRED and every column unchanged
    # Overview (D24): the original stays RE_CLEAN_REQUIRED forever, but nothing is unresolved any more.
    assert _ok(api.get(f"{API}/dev/operations/jobs", headers=OPS,
                       params={"status": "re_clean_required"}))["total"] == 1
    assert _ok(api.get(f"{API}/dev/operations/jobs/{original}", headers=OPS))["follow_up_job_ids"] == [follow_up]

    # --- Customer: linked bookings, no reviewer reason anywhere (D17, D18) ---
    bookings = {b["id"]: b for b in _ok(api.get(f"{API}/customer/jobs", headers=CUSTOMER))["items"]}
    assert bookings[original]["follow_up_id"] == follow_up and bookings[original]["follow_up_of"] is None
    assert bookings[follow_up]["follow_up_of"] == original and bookings[follow_up]["follow_up_id"] is None
    assert bookings[follow_up]["stage"]["code"] == "completed"
    for job_id in (original, follow_up):
        for path in ("", "/timeline", "/completion"):
            body = api.get(f"{API}/customer/jobs/{job_id}{path}", headers=CUSTOMER)
            assert body.status_code == 200 and REVIEWER_REASON not in body.text


# --- Evidence gate with the DEFAULT verifier -----------------------------------------------------------------


def test_the_default_verifier_refuses_every_re_clean_pass_and_a_failure_stays_open(
        api: TestClient, database: Database, clock: Clock) -> None:
    original, issue = _failed_booking(api, clock)
    follow_up = _ok(_re_clean(api, original, issue), 201)["id"]
    _dispatch_and_accept(api, follow_up, OTHER_WORKER_ID, OTHER_WORKER)  # Operations chose another worker
    _visit(api, clock, follow_up, OTHER_WORKER, RE_CLEAN_AT, ("mock://before-2", "mock://after-2"))

    state = _state(database)
    error = _refused(api.post(f"{API}/dev/quality/jobs/{follow_up}/review", headers=QUALITY,
                              json={"result": "passed"}), 409, "evidence_not_verifiable")
    assert len(error["details"]["unverifiable_evidence_ids"]) == 2
    assert _state(database) == state  # nothing written: still QUALITY_REVIEW, review pending, issue IN_PROGRESS
    assert _ok(api.get(f"{API}/dev/quality/jobs/{follow_up}", headers=QUALITY))["review"]["status"] == "pending"

    # A failure is always allowed: auditable, and nothing happens automatically (D15).
    new_issue = _fail(api, follow_up, "Still streaked.")
    assert _issue(database, issue).status == "in_progress"
    assert _issue(database, new_issue).status == "open"
    assert _summary(api) == {"open": 1, "in_progress": 1, "unresolved": 2}
    failed = _events(api, original)[-1]
    assert (failed["event_type"], failed["actor_type"]) == ("re_clean_failed", "quality_reviewer")
    assert failed["metadata"] == {"follow_up_job_id": follow_up, "issue_id": new_issue}
    with database.session_factory() as session:  # no automatic follow-up, no automatic offer
        assert session.scalar(select(func.count()).select_from(Job).where(Job.re_clean_of_job_id == follow_up)) == 0
    assert _history(api, follow_up)[-1] == FAILED


def test_a_test_verifier_cannot_make_mock_evidence_valid(make_api: AppFactory, database: Database,
                                                          clock: Clock) -> None:
    verifier = StoredEvidenceVerifier()
    verifier.is_verifiable = lambda evidence: True  # type: ignore[method-assign]  # accepts anything
    api = make_api(verifier=verifier)
    original, issue = _failed_booking(api, clock)
    follow_up = _ok(_re_clean(api, original, issue), 201)["id"]
    _dispatch_and_accept(api, follow_up, WORKER_ID, WORKER)
    _visit(api, clock, follow_up, WORKER, RE_CLEAN_AT, ("store://ok.jpg", "MOCK://after-3"))
    error = _refused(api.post(f"{API}/dev/quality/jobs/{follow_up}/review", headers=QUALITY,
                              json={"result": "passed"}), 409, "evidence_not_verifiable")
    assert len(error["details"]["unverifiable_evidence_ids"]) == 1  # mock:// is never valid (D4)


def test_first_visits_are_not_gated(api: TestClient, clock: Clock) -> None:
    """The gate is for re-cleans only: an ordinary job still passes as before."""
    _ok(api.post(f"{API}/customer/session", headers=CUSTOMER, json={}))
    job_id = _ok(api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "plain-0001"},
                          json=BOOKING), 201)["id"]
    _prepare_operations(api)
    _ok(api.put(f"{API}/dev/operations/jobs/{job_id}/territory", headers=OPS, json={"territory_id": TERRITORY}))
    _ok(api.post(f"{API}/dev/operations/jobs/{job_id}/validate", headers=OPS))
    _dispatch_and_accept(api, job_id, WORKER_ID, WORKER)
    _visit(api, clock, job_id, WORKER, SERVICE_AT, ("mock://b", "mock://a"))
    assert _ok(api.post(f"{API}/dev/quality/jobs/{job_id}/review", headers=QUALITY,
                        json={"result": "passed"}))["job"]["status"] == "completed"


# --- Repeated failure: a second re-clean resolves the whole chain -------------------------------------------


def test_a_second_re_clean_after_a_repeated_failure_resolves_every_issue_of_the_chain(
        make_api: AppFactory, database: Database, clock: Clock) -> None:
    api = make_api(verifier=StoredEvidenceVerifier())
    original, first_issue = _failed_booking(api, clock)
    first = _ok(_re_clean(api, original, first_issue), 201)["id"]
    _dispatch_and_accept(api, first, WORKER_ID, WORKER)
    _visit(api, clock, first, WORKER, RE_CLEAN_AT, ("store://1b", "store://1a"))
    second_issue = _fail(api, first, "Grout still dirty.")

    # The failed follow-up's own issue is the next link; the original's issue cannot be re-used.
    _refused(_re_clean(api, original, first_issue, SECOND_RE_CLEAN_AT), 409, "re_clean_exists")
    second = _ok(_re_clean(api, first, second_issue, SECOND_RE_CLEAN_AT), 201)["id"]
    assert _ok(api.get(f"{API}/dev/operations/jobs/{second}", headers=OPS))["re_clean_of_job_id"] == first
    _dispatch_and_accept(api, second, OTHER_WORKER_ID, OTHER_WORKER)
    _visit(api, clock, second, OTHER_WORKER, SECOND_RE_CLEAN_AT, ("store://2b", "store://2a"))
    packet = _ok(api.get(f"{API}/dev/quality/jobs/{second}", headers=QUALITY))
    assert [step["job_id"] for step in packet["re_clean_history"]] == [original, first]  # root derived, oldest first
    _ok(api.post(f"{API}/dev/quality/jobs/{second}/review", headers=QUALITY, json={"result": "passed"}))

    assert _issue(database, first_issue).status == "resolved"
    assert _issue(database, second_issue).status == "resolved"
    assert _summary(api)["unresolved"] == 0
    # The root records the chain's outcomes; the second follow-up's creation is on its parent.
    root_events = [(e["event_type"], (e["metadata"] or {}).get("follow_up_job_id")) for e in _events(api, original)]
    assert root_events[-3:] == [("re_clean_created", first), ("re_clean_failed", first),
                                ("re_clean_resolved", second)]
    assert _events(api, original)[-1]["metadata"]["resolved_issue_ids"] == [second_issue, first_issue]
    assert [e["event_type"] for e in _events(api, first)][-1] == "re_clean_created"  # created on the parent
    assert _ok(api.get(f"{API}/dev/operations/jobs/{first}", headers=OPS))["status"] == "re_clean_required"


# --- Authorization and refusals (each writes nothing) ------------------------------------------------------


def test_only_operations_may_create_a_re_clean_or_read_the_summary(api: TestClient, database: Database,
                                                                    clock: Clock) -> None:
    original, issue = _failed_booking(api, clock)
    state = _state(database)
    body = {"issue_id": issue, "scheduled_at": RE_CLEAN_AT.isoformat()}
    for headers in (QUALITY, WORKER, CUSTOMER):
        response = api.post(f"{API}/dev/operations/jobs/{original}/re-clean", headers=headers, json=body)
        assert response.status_code in (401, 403), (headers, response.text)
        assert api.get(f"{API}/dev/operations/quality-issues/summary", headers=headers).status_code in (401, 403)
    assert api.post(f"{API}/dev/operations/jobs/{original}/re-clean", json=body).status_code == 401
    assert _state(database) == state


def test_every_refusal_writes_nothing(api: TestClient, database: Database, clock: Clock) -> None:
    original, issue = _failed_booking(api, clock)
    state = _state(database)

    _refused(_re_clean(api, "job-unknown", issue), 404)
    _refused(_re_clean(api, original, "issue-unknown"), 404)
    for at, kind in ((clock.now - timedelta(minutes=1), "schedule_too_soon"),
                     (clock.now + timedelta(days=31), "schedule_too_far"),
                     (datetime(2030, 1, 4, 17, 0, tzinfo=UTC), "window_crosses_local_date")):  # 22:30 IST + 120 min
        response = _re_clean(api, original, issue, at)
        assert response.status_code == 422 and response.json()["error"]["details"][0]["type"] == kind, response.text
    for bad in ({"issue_id": issue}, {"issue_id": " ", "scheduled_at": RE_CLEAN_AT.isoformat()},
                {"issue_id": issue, "scheduled_at": "2030-01-04T10:00:00"},  # no offset
                {"issue_id": issue, "scheduled_at": RE_CLEAN_AT.isoformat(), "worker_id": WORKER_ID},
                {"issue_id": issue, "scheduled_at": RE_CLEAN_AT.isoformat(), "note": "internal"}):
        assert api.post(f"{API}/dev/operations/jobs/{original}/re-clean", headers=OPS, json=bad).status_code == 422
    assert _state(database) == state

    # Validation reuses the customer-job checks: an inactive territory refuses.
    with database.session_factory() as session, session.begin():
        session.execute(update(ServiceTerritory).values(active=False))
    error = _refused(_re_clean(api, original, issue), 409, "validation_failures")
    assert error["details"]["validation_failures"] == ["territory_inactive"]
    with database.session_factory() as session, session.begin():
        session.execute(update(ServiceTerritory).values(active=True))

    # The issue must still be OPEN.
    with database.session_factory() as session, session.begin():
        session.execute(update(QualityIssue).where(QualityIssue.id == issue).values(status="closed"))
    _refused(_re_clean(api, original, issue), 409, "issue_not_open")
    with database.session_factory() as session, session.begin():
        session.execute(update(QualityIssue).where(QualityIssue.id == issue).values(status="open"))

    # D21: no customer-facing follow-up for a job without a customer.
    with database.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == original).values(customer_id=None))
    _refused(_re_clean(api, original, issue), 409, "customer_required")
    with database.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == original).values(customer_id="cust-e2e"))

    # U3: a package definition that no longer exists unchanged is never silently replaced.
    with database.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == original).values(package_id="no-such-package",
                                                                     package_version=1, quantity=1))
    error = _refused(_re_clean(api, original, issue), 409, "service_definition_invalid")
    assert error["details"]["problems"] == ["package_unknown"]
    with database.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == original).values(package_id=None, package_version=None,
                                                                     quantity=None))
    assert _state(database) == state

    # Only a RE_CLEAN_REQUIRED job: its follow-up (READY_FOR_DISPATCH) with an issue on it is refused.
    follow_up = _ok(_re_clean(api, original, issue), 201)["id"]
    with database.session_factory() as session, session.begin():
        session.add(QualityIssue(id="issue-stray", job_id=follow_up, issue_type="re_clean_required", status="open",
                                 description="x", created_at=clock.now, updated_at=clock.now))
    after = _state(database)
    _refused(_re_clean(api, follow_up, "issue-stray"), 409, "not_re_clean_required")
    _refused(_re_clean(api, follow_up, issue), 404)  # the original's issue is not the follow-up's
    _refused(_re_clean(api, original, issue, RE_CLEAN_AT + timedelta(hours=1)), 409, "re_clean_exists")
    assert _state(database) == after


def test_short_notice_re_cleans_skip_only_the_customer_lead_time(api: TestClient, clock: Clock) -> None:
    """U2: 30 minutes ahead is too soon for a customer booking, not for Operations."""
    original, issue = _failed_booking(api, clock)
    soon = clock.now + timedelta(minutes=30)
    created = _ok(_re_clean(api, original, issue, soon, priority="urgent"), 201)
    assert created["priority"] == "urgent" and created["scheduled_at"] == soon.isoformat()


def test_the_command_is_absent_while_the_workflow_is_disabled(make_api: AppFactory, database: Database,
                                                                clock: Clock) -> None:
    api = make_api(enabled=False)
    original, issue = _failed_booking(api, clock)
    state = _state(database)
    assert _re_clean(api, original, issue).status_code == 404
    assert _state(database) == state
    # Reads are additive and always served.
    assert _summary(api) == {"open": 1, "in_progress": 0, "unresolved": 1}
    job = _ok(api.get(f"{API}/dev/operations/jobs/{original}", headers=OPS))
    assert (job["re_clean_of_job_id"], job["re_clean_issue_id"], job["follow_up_job_ids"]) == (None, None, [])


# --- Atomic rollback ------------------------------------------------------------------------------------------


def test_a_failure_late_in_creation_rolls_everything_back(api: TestClient, database: Database, clock: Clock,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    original, issue = _failed_booking(api, clock)
    state = _state(database)
    real = service_module.record_job_event

    def fail_on_the_last_step(db: Any, **kwargs: Any) -> Any:
        if kwargs["event_type"] == JobEventType.RE_CLEAN_CREATED:
            raise RuntimeError("simulated failure after the follow-up was inserted and queued")
        return real(db, **kwargs)

    monkeypatch.setattr(service_module, "record_job_event", fail_on_the_last_step)
    assert _re_clean(api, original, issue).status_code == 500
    assert _state(database) == state  # no follow-up, issue still OPEN, no event
    monkeypatch.setattr(service_module, "record_job_event", real)
    assert _re_clean(api, original, issue).status_code == 201


def test_a_failure_while_resolving_the_chain_rolls_the_pass_back(make_api: AppFactory, database: Database,
                                                                  clock: Clock,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    api = make_api(verifier=StoredEvidenceVerifier())
    original, issue = _failed_booking(api, clock)
    follow_up = _ok(_re_clean(api, original, issue), 201)["id"]
    _dispatch_and_accept(api, follow_up, WORKER_ID, WORKER)
    _visit(api, clock, follow_up, WORKER, RE_CLEAN_AT, ("store://b", "store://a"))
    state = _state(database)
    real = chain_module.record_job_event

    def fail_on_resolution(db: Any, **kwargs: Any) -> Any:
        if kwargs["event_type"] == JobEventType.RE_CLEAN_RESOLVED:
            raise RuntimeError("simulated failure after the issue was resolved")
        return real(db, **kwargs)

    monkeypatch.setattr(chain_module, "record_job_event", fail_on_resolution)
    assert api.post(f"{API}/dev/quality/jobs/{follow_up}/review", headers=QUALITY,
                    json={"result": "passed"}).status_code == 500
    assert _state(database) == state  # still QUALITY_REVIEW, review pending, issue IN_PROGRESS
    monkeypatch.setattr(chain_module, "record_job_event", real)
    _ok(api.post(f"{API}/dev/quality/jobs/{follow_up}/review", headers=QUALITY, json={"result": "passed"}))


# --- Concurrency ----------------------------------------------------------------------------------------------


def test_simultaneous_identical_creates_make_one_follow_up(api: TestClient, database: Database,
                                                           clock: Clock) -> None:
    original, issue = _failed_booking(api, clock)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: _re_clean(api, original, issue), range(4)))
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 200, 200, 201], [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Job).where(Job.re_clean_of_job_id == original)) == 1
    assert [e["event_type"] for e in _events(api, original)].count("re_clean_created") == 1


def test_simultaneous_different_creates_make_one_follow_up_and_one_conflict(api: TestClient, database: Database,
                                                                            clock: Clock) -> None:
    original, issue = _failed_booking(api, clock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda priority: _re_clean(api, original, issue, priority=priority),
                                  ("high", "urgent")))
    assert sorted(r.status_code for r in responses) == [201, 409], [r.text for r in responses]
    conflict = next(r for r in responses if r.status_code == 409).json()["error"]["details"]
    created = next(r for r in responses if r.status_code == 201).json()
    assert conflict == {"reason": "re_clean_exists", "follow_up_job_id": created["id"]}
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Job).where(Job.re_clean_of_job_id == original)) == 1


def test_a_create_that_loses_a_race_is_answered_like_a_retry(
        api: TestClient, database: Database, clock: Clock, monkeypatch: pytest.MonkeyPatch,
        request: pytest.FixtureRequest) -> None:
    """Deterministic: a competing create commits between this request's
    checks and its writes; the issue's compare-and-set then finds the
    winner. (SQLite only: on PostgreSQL the original job's row lock
    serialises the two requests before the checks.)"""
    if request.node.callspec.params["database"] != "sqlite":
        pytest.skip("the row lock prevents this interleaving on PostgreSQL")
    original, issue = _failed_booking(api, clock)
    real = service_module.service_definition_problems
    raced = []

    def competitor_wins(job: Job) -> list[str]:
        if not raced:
            raced.append(True)
            with database.session_factory() as other, other.begin():
                service_module.create_re_clean(other, original, service_module.ReCleanRequest(
                    issue_id=issue, scheduled_at=RE_CLEAN_AT), "ops-other", clock.now)
        return real(job)

    monkeypatch.setattr(service_module, "service_definition_problems", competitor_wins)
    replay = _re_clean(api, original, issue)
    assert replay.status_code == 200, replay.text  # same request: the winner, as a retry
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Job).where(Job.re_clean_of_job_id == original)) == 1


def test_simultaneous_quality_decisions_on_a_follow_up_record_one(api: TestClient, database: Database,
                                                                   clock: Clock) -> None:
    original, issue = _failed_booking(api, clock)
    follow_up = _ok(_re_clean(api, original, issue), 201)["id"]
    _dispatch_and_accept(api, follow_up, WORKER_ID, WORKER)
    _visit(api, clock, follow_up, WORKER, RE_CLEAN_AT, ("mock://b", "mock://a"))

    def decide(headers: dict[str, str]) -> Any:
        return api.post(f"{API}/dev/quality/jobs/{follow_up}/review", headers=headers,
                        json={"result": "failed", "reason": "Not acceptable."})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(decide, (QUALITY, OTHER_QUALITY)))
    assert sorted(r.status_code for r in responses) == [200, 409], [r.text for r in responses]
    with database.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(QualityIssue)
                              .where(QualityIssue.job_id == follow_up)) == 1
    assert [e["event_type"] for e in _events(api, original)].count("re_clean_failed") == 1
    assert _issue(database, issue).status == "in_progress"
