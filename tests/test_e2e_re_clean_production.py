"""Phase 2.4F: the re-clean workflow end to end through PRODUCTION routes and
identities only — customer (Firebase, fake verifier), Operations and Quality
Reviewer (Microsoft Entra tokens, real verifier with test keys, separate
grants), worker (Firebase, linked by Operations).

    booking → explicit dispatch → visit → customer confirms → review FAILS
    → Operations create the linked follow-up (never dispatched) → explicit
    dispatch → its own visit → customer confirms → review PASSES with
    verifiable evidence → the issue is resolved; the original keeps its
    RE_CLEAN_REQUIRED outcome and history.

The app is production-configured with RE_CLEAN_WORKFLOW_ENABLED on. Phase
2.9A: production accepts only server-verified uploads, so each visit uploads
real JPEGs through the Worker API into the in-memory storage double (flagged
real), and the pass is checked by the app's own `PersistedEvidenceVerifier`,
which re-reads them (the production startup check:
`tests/test_re_clean_production.py`).
With the flag off, the same workflows run unchanged and the command is absent.

Runs on SQLite, and on PostgreSQL when `ECOHOMELY_TEST_POSTGRES_URL` is a
disposable database (`tests/disposable_db.py`)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.availability.models import WorkerAvailability, WorkerCapacity
from app.core.clock import get_now
from app.core.errors import ApiError
from app.customers.identity import VerifiedCustomerIdentity
from app.db.base import Base
from app.db.session import Database
from app.eligibility.models import WorkerQualification, WorkerSkill
from app.jobs.completion_models import (
    CustomerConfirmation, JobChecklistItem, JobEvidence, QualityIssue, QualityReview,
)
from app.jobs.models import Job
from app.offers.models import JobOffer
from app.reclean.evidence import require_verifiable_evidence
from app.schedule.models import WorkerScheduleEntry
from tests.conftest import FakeCustomerIdentityProvider, bearer
from tests.disposable_db import assert_disposable, disposable_postgres_url
from tests.production_auth import (
    OPS_ID, QUALITY_ID, FakeWorkerIdentityProvider, create_production_app, db_fingerprint, ops, quality,
    seed_staff, upload_evidence, worker_identity,
)
from tests.test_e2e_booking_lifecycle import (
    BOOKING, EXPECTED_HISTORY, LAT, LNG, OTHER_WORKER_ID, SERVICE_AT, TERRITORY, WORKER_ID, Clock, _ok, _schema,
)

PG_URL = disposable_postgres_url()
API = "/api/v1"
OPS_API = f"{API}/operations"
RE_CLEAN_AT = datetime(2030, 1, 4, 4, 30, tzinfo=UTC)  # Fri 10:00 IST
REASON = "Grout not cleaned; mirror streaked."  # internal: never shown to the customer

CUSTOMER = bearer("firebase-customer-1")
WORKER = bearer("firebase-worker-1")
OTHER_WORKER = bearer("firebase-worker-2")
CUSTOMER_TOKENS = {"firebase-customer-1": VerifiedCustomerIdentity(provider="firebase", subject="uid-customer-1",
                                                                   phone_number="+919811100001")}
WORKER_TOKENS = {"firebase-worker-1": worker_identity("uid-worker-1", "+919000000001"),
                 "firebase-worker-2": worker_identity("uid-worker-2", "+919000000002")}

# Fields the follow-up takes from the original (U3), as the Operations API shows them.
COPIED = ("customer_name", "service_category", "package_name", "instructions", "address", "area", "latitude",
          "longitude", "estimated_duration_minutes", "priority", "territory_id")
FAILED = ("quality_failed", "quality_review", "re_clean_required", "quality_reviewer")


class StoredEvidenceStandIn:
    """TEST ONLY: models a future verifier backed by evidence storage."""

    verifies_real_evidence = True

    def is_verifiable(self, evidence: JobEvidence) -> bool:
        return evidence.reference.startswith("store://")


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 'prod_re_clean.db'}")
    _schema(db)
    seed_staff(db)
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _app(database: Database, clock: Clock, *, enabled: bool) -> TestClient:
    app = create_production_app(database, settings={"re_clean_workflow_enabled": enabled},
                                customer_identity_provider=FakeCustomerIdentityProvider(dict(CUSTOMER_TOKENS)),
                                worker_identity_provider=FakeWorkerIdentityProvider(dict(WORKER_TOKENS)))
    app.dependency_overrides[get_now] = lambda: clock.now
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def api(database: Database, clock: Clock) -> Iterator[TestClient]:
    with _app(database, clock, enabled=True) as client:
        yield client


@pytest.fixture
def api_flag_off(database: Database, clock: Clock) -> Iterator[TestClient]:
    with _app(database, clock, enabled=False) as client:
        yield client


# --- Helpers -------------------------------------------------------------------------------------------------


def _prepare(api: TestClient) -> None:
    _ok(api.put(f"{OPS_API}/territories/{TERRITORY}", headers=ops(),
                json={"name": "Indiranagar", "code": "IND", "active": True}))
    for worker_id, uid, headers in ((WORKER_ID, "uid-worker-1", WORKER),
                                    (OTHER_WORKER_ID, "uid-worker-2", OTHER_WORKER)):
        base = f"{OPS_API}/workers/{worker_id}"
        _ok(api.put(f"{base}/identity", headers=ops(), json={"firebase_uid": uid}))
        _ok(api.put(f"{base}/territories/{TERRITORY}", headers=ops(), json={"active": True}))
        _ok(api.put(f"{base}/skills/cleaning", headers=ops(), json={"level": "basic", "status": "active"}))
        _ok(api.put(f"{base}/qualifications/cleaning", headers=ops(), json={"status": "approved"}))
        _ok(api.put(f"{base}/capacity", headers=ops(), json={"max_capacity": 3}))
        _ok(api.put(f"{base}/schedule", headers=ops(), json={"entries": [
            {"day_of_week": day, "start_time": "08:00", "end_time": "20:00"} for day in range(7)]}))
        _ok(api.put(f"{API}/worker/availability", headers=headers, json={"status": "available"}))


def _dispatch(api: TestClient, job_id: str, worker_id: str, headers: dict[str, str]) -> str:
    offer = _ok(api.post(f"{OPS_API}/dispatch/jobs/{job_id}/offer", headers=ops(),
                         json={"valid_for_minutes": 30, "worker_id": worker_id}))["offer"]["id"]
    _ok(api.post(f"{API}/worker/offers/{offer}/accept", headers=headers))
    return offer


def _visit(api: TestClient, clock: Clock, job_id: str, headers: dict[str, str], at: datetime, key: str) -> None:
    """The worker's visit through evidence (uploaded photos), then the customer's confirmation."""
    jobs = f"{API}/worker/jobs/{job_id}"
    clock.now = at - timedelta(minutes=30)
    _ok(api.post(f"{jobs}/start-journey", headers=headers))
    clock.now = at
    _ok(api.post(f"{jobs}/arrive", headers=headers, json={"latitude": LAT, "longitude": LNG, "accuracy_meters": 10}))
    _ok(api.post(f"{jobs}/confirm-scope", headers=headers))
    _ok(api.post(f"{jobs}/start", headers=headers))
    clock.now = at + timedelta(minutes=100)
    items = upload_evidence(api, job_id, headers, now=clock.now, key=key)
    checklist = _ok(api.get(f"{jobs}/checklist", headers=headers))
    _ok(api.post(f"{jobs}/checklist", headers=headers, json={"items": [
        {"item_id": item["id"], "completed": True} for item in checklist["items"]]}))
    _ok(api.post(f"{jobs}/evidence", headers=headers, json={"items": items}))
    # The quality review cannot start before the customer has confirmed (D14).
    assert api.post(f"{API}/quality/jobs/{job_id}/review", headers=quality(),
                    json={"result": "passed"}).status_code == 404  # no review exists yet: out of scope
    _ok(api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER, json={"decision": "confirmed"}))


def _failed_booking(api: TestClient, clock: Clock) -> tuple[str, str]:
    _ok(api.post(f"{API}/customer/session", headers=CUSTOMER, json={"name": "Asha Rao"}), 201)
    job_id = _ok(api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "prod-re-clean-1"},
                          json=BOOKING), 201)["id"]
    _prepare(api)
    _ok(api.put(f"{OPS_API}/jobs/{job_id}/territory", headers=ops(), json={"territory_id": TERRITORY}))
    _ok(api.post(f"{OPS_API}/jobs/{job_id}/validate", headers=ops()))
    _dispatch(api, job_id, WORKER_ID, WORKER)
    _visit(api, clock, job_id, WORKER, SERVICE_AT, "visit-original")
    failed = _ok(api.post(f"{API}/quality/jobs/{job_id}/review", headers=quality(),
                          json={"result": "failed", "reason": REASON}))
    return job_id, failed["issue"]["id"]


def _events(api: TestClient, job_id: str) -> list[dict[str, Any]]:
    return _ok(api.get(f"{OPS_API}/jobs/{job_id}/events", headers=ops()))["items"]


def _history(api: TestClient, job_id: str) -> list[tuple[Any, ...]]:
    return [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"]) for e in _events(api, job_id)]


def _readiness(database: Database) -> tuple[Any, ...]:
    """Every worker readiness record dispatch reads; nothing here may change on create."""
    with database.session_factory() as session:
        return tuple(
            tuple(sorted(tuple(getattr(row, c.key) for c in model.__table__.columns if c.key != "updated_at")
                         for row in session.scalars(select(model))))
            for model in (WorkerAvailability, WorkerCapacity, WorkerSkill, WorkerQualification, WorkerScheduleEntry))


def _count(database: Database, model: Any, job_id: str) -> int:
    with database.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(model.job_id == job_id)) or 0


# --- The full chain ------------------------------------------------------------------------------------------


def test_the_re_clean_lifecycle_through_production_identities(api: TestClient, database: Database,
                                                              clock: Clock) -> None:
    # A1-A6: booking, explicit dispatch, visit, confirmation, failed review.
    original, issue = _failed_booking(api, clock)
    assert _ok(api.get(f"{OPS_API}/jobs/{original}", headers=ops()))["status"] == "re_clean_required"
    original_history = _history(api, original)
    assert original_history == [*EXPECTED_HISTORY[:-1], FAILED]
    with database.session_factory() as session:
        original_row = {c.key: getattr(session.get(Job, original), c.key) for c in Job.__table__.columns}
    # A7: the issue is OPEN until Operations decide; the overview counts it.
    packet = _ok(api.get(f"{API}/quality/jobs/{original}", headers=quality()))
    assert [(i["id"], i["status"], i["description"]) for i in packet["issues"]] == [(issue, "open", REASON)]
    assert _ok(api.get(f"{OPS_API}/quality-issues/summary", headers=ops())) == {
        "open": 1, "in_progress": 0, "unresolved": 1}

    # B: only Operations may create; every refusal writes nothing.
    body = {"issue_id": issue, "scheduled_at": RE_CLEAN_AT.isoformat()}
    create = f"{OPS_API}/jobs/{original}/re-clean"
    before = db_fingerprint(database)
    assert api.post(create, headers=quality(), json=body).status_code == 403   # Quality Reviewer
    assert api.post(create, headers=WORKER, json=body).status_code == 401      # a worker's Firebase token
    assert api.post(create, headers=CUSTOMER, json=body).status_code == 401    # a customer's Firebase token
    assert api.post(create, json=body).status_code == 401
    assert api.post(f"{OPS_API}/dispatch/jobs/{original}/offer", headers=quality(),
                    json={"valid_for_minutes": 30, "worker_id": WORKER_ID}).status_code == 403
    assert api.get(f"{OPS_API}/quality-issues/summary", headers=quality()).status_code == 403
    assert db_fingerprint(database) == before

    # A8: Operations create the linked follow-up (one transaction; never dispatched).
    readiness = _readiness(database)
    created = _ok(api.post(create, headers=ops(), json=body), 201)
    follow_up = created["id"]
    assert _ok(api.post(create, headers=ops(), json=body))["id"] == follow_up  # identical retry: 200
    assert _readiness(database) == readiness  # no eligibility / capacity / availability / schedule change

    # A9: the approved job-defining fields are copied ...
    original_view = _ok(api.get(f"{OPS_API}/jobs/{original}", headers=ops()))
    assert {f: created[f] for f in COPIED} == {f: original_view[f] for f in COPIED}
    assert created["scheduled_at"] == RE_CLEAN_AT.isoformat()
    assert (created["re_clean_of_job_id"], created["re_clean_issue_id"]) == (original, issue)
    with database.session_factory() as session:
        row, source = session.get(Job, follow_up), session.get(Job, original)
        assert row is not None and source is not None
        assert row.customer_id == source.customer_id
        assert (row.package_id, row.package_version, row.quantity) == (
            source.package_id, source.package_version, source.quantity)
        # A10: ... and nothing of the visit is: no worker, offer, arrival, checklist,
        # evidence, confirmation, review, issue; no customer idempotency key.
        assert (row.assigned_worker_id, row.arrived_at, row.scope_confirmed_at, row.checklist_completed_at,
                row.evidence_submitted_at, row.idempotency_key) == (None, None, None, None, None, None)
    for model in (JobOffer, JobChecklistItem, JobEvidence, CustomerConfirmation, QualityReview, QualityIssue):
        assert _count(database, model, follow_up) == 0, model.__name__
    assert created["status"] == "ready_for_dispatch" and created["assigned_worker_id"] is None
    queued = _events(api, follow_up)
    assert [(e["event_type"], e["actor_type"]) for e in queued] == [
        ("requested", "system"), ("validated", "system"), ("dispatch_ready", "system")]
    assert queued[0]["metadata"] == {"requested_by": OPS_ID, "re_clean_of_job_id": original, "issue_id": issue}
    assert _ok(api.get(f"{API}/quality/jobs/{original}", headers=quality()))["issues"][0]["status"] == "in_progress"

    # A11: dispatch is explicit and separate; the ORIGINAL worker is eligible on equal terms.
    context = _ok(api.get(f"{OPS_API}/jobs/{follow_up}/dispatch-context", headers=ops()))
    assert context["dispatchable"] is True and context["pending_offers"] == []
    assert next(c for c in context["candidates"] if c["worker_id"] == WORKER_ID)["exclusion_reasons"] == []
    _dispatch(api, follow_up, WORKER_ID, WORKER)
    assert _ok(api.get(f"{API}/worker/capacity", headers=WORKER))["current_workload"] == 1

    # A12-A13: the follow-up's own visit and the customer's confirmation.
    _visit(api, clock, follow_up, WORKER, RE_CLEAN_AT, "visit-follow-up")

    # A14: the Quality Reviewer (only) passes it — the packet shows the linked history.
    packet = _ok(api.get(f"{API}/quality/jobs/{follow_up}", headers=quality()))
    assert packet["job"]["re_clean_of_job_id"] == original
    assert [step["job_id"] for step in packet["re_clean_history"]] == [original]
    review = f"{API}/quality/jobs/{follow_up}/review"
    assert api.post(review, headers=ops(), json={"result": "passed"}).status_code == 403
    passed = _ok(api.post(review, headers=quality(), json={"result": "passed"}))
    assert passed["job"]["status"] == "completed"

    # A15: the linked issue is resolved; nothing is unresolved.
    with database.session_factory() as session:
        resolved = session.get(QualityIssue, issue)
        assert resolved is not None and resolved.status == "resolved"
        assert resolved.resolution_note == f"Re-cleaned by job {follow_up}."
    assert _ok(api.get(f"{OPS_API}/quality-issues/summary", headers=ops()))["unresolved"] == 0

    # A16: the original keeps its outcome, its row and its history; two audit events appended.
    with database.session_factory() as session:
        assert {c.key: getattr(session.get(Job, original), c.key) for c in Job.__table__.columns} == original_row
    events = _events(api, original)
    assert _history(api, original)[:len(original_history)] == original_history
    appended = events[len(original_history):]
    assert [(e["event_type"], e["actor_type"], e["actor_id"]) for e in appended] == [
        ("re_clean_created", "system", None), ("re_clean_resolved", "quality_reviewer", QUALITY_ID)]
    assert appended[0]["metadata"] == {"follow_up_job_id": follow_up, "issue_id": issue, "requested_by": OPS_ID}
    assert appended[1]["metadata"] == {"follow_up_job_id": follow_up, "resolved_issue_ids": [issue]}

    # A17: two independently traceable jobs, linked both ways, for every party.
    assert _history(api, follow_up) == [
        ("requested", None, "requested", "system"), ("validated", "requested", "validated", "system"),
        ("dispatch_ready", "validated", "ready_for_dispatch", "system"),
        *EXPECTED_HISTORY[3:-1], ("quality_passed", "quality_review", "completed", "quality_reviewer")]
    assert _ok(api.get(f"{OPS_API}/jobs/{original}", headers=ops()))["follow_up_job_ids"] == [follow_up]
    mine = {j["id"]: j for j in _ok(api.get(f"{API}/worker/jobs", headers=WORKER))["items"]}
    assert (mine[original]["status"], mine[original]["re_clean_of_job_id"]) == ("re_clean_required", None)
    assert (mine[follow_up]["status"], mine[follow_up]["re_clean_of_job_id"]) == ("completed", original)
    bookings = {b["id"]: b for b in _ok(api.get(f"{API}/customer/jobs", headers=CUSTOMER))["items"]}
    assert (bookings[original]["follow_up_id"], bookings[follow_up]["follow_up_of"]) == (follow_up, original)
    # No reviewer reason or internal quality information reaches the customer.
    for job_id in (original, follow_up):
        for path in ("", "/timeline", "/completion"):
            response = api.get(f"{API}/customer/jobs/{job_id}{path}", headers=CUSTOMER)
            assert response.status_code == 200
            for internal in (REASON, issue, "re_clean", "quality_failed", "issue_id", OPS_ID, QUALITY_ID):
                assert internal not in response.text, (job_id, path, internal)


def test_the_flag_off_leaves_every_workflow_unchanged(api_flag_off: TestClient, database: Database,
                                                      clock: Clock) -> None:
    api = api_flag_off
    original, issue = _failed_booking(api, clock)  # booking, dispatch, visit, confirmation, failed review: unchanged
    assert _history(api, original) == [*EXPECTED_HISTORY[:-1], FAILED]
    before = db_fingerprint(database)
    response = api.post(f"{OPS_API}/jobs/{original}/re-clean", headers=ops(),
                        json={"issue_id": issue, "scheduled_at": RE_CLEAN_AT.isoformat()})
    assert response.status_code == 404 and response.json()["error"]["message"] != "Job not found."  # not mounted
    assert db_fingerprint(database) == before
    assert _ok(api.get(f"{OPS_API}/quality-issues/summary", headers=ops()))["unresolved"] == 1
    assert _ok(api.get(f"{OPS_API}/jobs/{original}", headers=ops()))["follow_up_job_ids"] == []


def test_a_re_clean_without_evidence_can_never_pass() -> None:
    """Missing evidence (unreachable through the routes, which require before
    and after evidence) is still refused at the pass boundary."""
    with pytest.raises(ApiError) as refused:
        require_verifiable_evidence([], StoredEvidenceStandIn())
    assert refused.value.details == {"reason": "evidence_not_verifiable", "unverifiable_evidence_ids": []}
