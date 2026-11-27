"""Phase 2: the booking lifecycle through PRODUCTION routes and identities only.

A production-configured app (no dev provider, no `/dev` route) with:
customer = Firebase identity (fake verifier) → `POST /customer/session`;
operations / quality = Microsoft Entra ID tokens (real verifier, test keys)
mapped to `staff_members` + explicit grants; worker = Firebase identity linked
by Operations (`PUT /operations/workers/{id}/identity`), never by phone.

The job's recorded history is the exact Phase 1.1 sequence; the operator and
reviewer recorded on it are the staff ids from the database. Runs on SQLite,
and on PostgreSQL when `ECOHOMELY_TEST_POSTGRES_URL` is a disposable database.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.customers.identity import VerifiedCustomerIdentity
from app.db.base import Base
from app.db.session import Database
from tests.conftest import bearer
from tests.disposable_db import assert_disposable, disposable_postgres_url
from tests.production_auth import (
    BOTH_OID, OPS_ID, QUALITY_ID, db_fingerprint, entra_token, ops, production_app, quality, seed_staff,
    upload_evidence, worker_identity,
)
from tests.test_e2e_booking_lifecycle import (
    BOOKING, EXPECTED_HISTORY, LAT, LNG, OTHER_WORKER_ID, SERVICE_AT, TERRITORY, WORKER_ID, Clock, _ok, _schema,
)

PG_URL = disposable_postgres_url()
API = "/api/v1"
OPS_API = f"{API}/operations"

CUSTOMER = bearer("firebase-customer-1")
WORKER = bearer("firebase-worker-1")
OTHER_WORKER = bearer("firebase-worker-2")
UNLINKED = bearer("firebase-unlinked")
CUSTOMER_TOKENS = {"firebase-customer-1": VerifiedCustomerIdentity(provider="firebase", subject="uid-customer-1",
                                                                   phone_number="+919811100001")}
WORKER_TOKENS = {"firebase-worker-1": worker_identity("uid-worker-1", "+919000000001"),
                 "firebase-worker-2": worker_identity("uid-worker-2", "+919000000002"),
                 "firebase-unlinked": worker_identity("uid-nobody", "+919000000003")}


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 'prod.db'}")
    _schema(db)  # guarded: workers w-e2e / w-other, customers (dev accounts, unused here)
    seed_staff(db)
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(params=["asgi", "http"])
def api(request: pytest.FixtureRequest, database: Database, clock: Clock) -> Iterator[TestClient]:
    """Phase 2.9C: every flow runs in-process (ASGI) AND over a real local
    HTTP socket served by uvicorn (`tests/http_server.py`)."""
    with production_app(database, worker_tokens=WORKER_TOKENS, customer_tokens=CUSTOMER_TOKENS,
                        now=lambda: clock.now, transport=request.param) as client:
        yield client


def _prepare(api: TestClient) -> None:
    """Operations set-up through the PRODUCTION operations API."""
    _ok(api.put(f"{OPS_API}/territories/{TERRITORY}", headers=ops(),
                json={"name": "Indiranagar", "code": "IND", "active": True}))
    for worker_id, uid, headers in ((WORKER_ID, "uid-worker-1", WORKER), (OTHER_WORKER_ID, "uid-worker-2", OTHER_WORKER)):
        base = f"{OPS_API}/workers/{worker_id}"
        _ok(api.put(f"{base}/identity", headers=ops(), json={"firebase_uid": uid}))
        _ok(api.put(f"{base}/territories/{TERRITORY}", headers=ops(), json={"active": True}))
        _ok(api.put(f"{base}/skills/cleaning", headers=ops(), json={"level": "basic", "status": "active"}))
        _ok(api.put(f"{base}/qualifications/cleaning", headers=ops(), json={"status": "approved"}))
        _ok(api.put(f"{base}/capacity", headers=ops(), json={"max_capacity": 3}))
        _ok(api.put(f"{base}/schedule", headers=ops(), json={"entries": [
            {"day_of_week": day, "start_time": "08:00", "end_time": "20:00"} for day in range(7)]}))
        _ok(api.put(f"{API}/worker/availability", headers=headers, json={"status": "available"}))


def test_production_has_no_dev_route(api: TestClient) -> None:
    paths = set(api.app.openapi()["paths"])  # type: ignore[attr-defined]
    assert not {p for p in paths if "/dev/" in p}
    assert f"{OPS_API}/jobs" in paths and f"{API}/quality/jobs/{{job_id}}/review" in paths
    assert api.get(f"{API}/dev/operations/jobs", headers=bearer("dev-operations:ops-1")).status_code == 404


def test_booking_lifecycle_through_production_identities(api: TestClient, database: Database,
                                                         clock: Clock) -> None:
    # --- Customer (Firebase): account, booking ---
    session = _ok(api.post(f"{API}/customer/session", headers=CUSTOMER, json={"name": "Asha Rao"}), 201)
    customer_id = session["customer"]["id"]
    job_id = _ok(api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": "prod-e2e-1"},
                          json=BOOKING), 201)["id"]

    # --- Before linking: a verified worker sign-in is not a worker ---
    _prepare_before = db_fingerprint(database)
    refused = api.get(f"{API}/worker/me", headers=UNLINKED)
    assert refused.status_code == 403 and refused.json()["error"]["details"] == {"reason": "worker_not_linked"}
    assert db_fingerprint(database) == _prepare_before

    # --- Operations (Entra): set-up, territory, validation, dispatch ---
    _prepare(api)
    assert _ok(api.get(f"{API}/worker/me", headers=WORKER))["id"] == WORKER_ID
    _ok(api.put(f"{OPS_API}/jobs/{job_id}/territory", headers=ops(), json={"territory_id": TERRITORY}))
    assert _ok(api.post(f"{OPS_API}/jobs/{job_id}/validate", headers=ops()))["status"] == "ready_for_dispatch"
    _ok(api.get(f"{OPS_API}/jobs/{job_id}/dispatch-context", headers=ops()))
    offer_id = _ok(api.post(f"{OPS_API}/dispatch/jobs/{job_id}/offer", headers=ops(),
                            json={"valid_for_minutes": 30, "worker_id": WORKER_ID}))["offer"]["id"]

    # --- Worker (Firebase, linked): acceptance and execution ---
    assert api.post(f"{API}/worker/offers/{offer_id}/accept", headers=OTHER_WORKER).status_code in (403, 404)
    _ok(api.post(f"{API}/worker/offers/{offer_id}/accept", headers=WORKER))
    jobs = f"{API}/worker/jobs/{job_id}"
    assert api.get(jobs, headers=OTHER_WORKER).status_code == 403  # another worker's job
    clock.now = SERVICE_AT
    for step in ("start-journey",):
        _ok(api.post(f"{jobs}/{step}", headers=WORKER))
    _ok(api.post(f"{jobs}/arrive", headers=WORKER, json={"latitude": LAT, "longitude": LNG, "accuracy_meters": 10}))
    _ok(api.post(f"{jobs}/confirm-scope", headers=WORKER))
    _ok(api.post(f"{jobs}/start", headers=WORKER))
    clock.now = SERVICE_AT + timedelta(minutes=100)
    checklist = _ok(api.get(f"{jobs}/checklist", headers=WORKER))
    _ok(api.post(f"{jobs}/checklist", headers=WORKER, json={"items": [
        {"item_id": item["id"], "completed": True} for item in checklist["items"]]}))
    # Phase 2.9A: production never accepts placeholder evidence; nothing is written.
    before = db_fingerprint(database)
    refused = api.post(f"{jobs}/evidence", headers=WORKER, json={"items": [
        {"type": "before", "reference": "mock://before-1"}, {"type": "after", "reference": "mock://after-1"}]})
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["details"] == {"reason": "placeholder_evidence_not_accepted"}
    assert db_fingerprint(database) == before
    _ok(api.post(f"{jobs}/evidence", headers=WORKER, json={"items": upload_evidence(
        api, job_id, WORKER, now=clock.now, key="e2e-production")}))

    # --- Customer confirms ---
    _ok(api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER, json={"decision": "confirmed"}))

    # --- Quality: Operations may NOT review; the Quality Reviewer may ---
    review = f"{API}/quality/jobs/{job_id}/review"
    before = db_fingerprint(database)
    assert api.post(review, headers=ops(), json={"result": "passed"}).status_code == 403
    assert api.post(review, headers=WORKER, json={"result": "passed"}).status_code == 401
    assert api.post(review, headers=CUSTOMER, json={"result": "passed"}).status_code == 401
    assert db_fingerprint(database) == before  # refused: nothing written
    _ok(api.post(review, headers=quality(), json={"result": "passed"}))
    assert _ok(api.get(jobs, headers=WORKER))["status"] == "completed"

    # --- The history: the exact sequence, attributed to the real principals ---
    events = _ok(api.get(f"{OPS_API}/jobs/{job_id}/events", headers=ops()))["items"]
    assert [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"]) for e in events] == EXPECTED_HISTORY
    by_type = {e["event_type"]: e for e in events}
    assert by_type["requested"]["actor_id"] == customer_id
    assert by_type["customer_confirmed"]["actor_id"] == customer_id
    assert by_type["accepted"]["actor_id"] == WORKER_ID
    assert by_type["evidence_submitted"]["actor_id"] == WORKER_ID
    assert by_type["quality_passed"]["actor_id"] == QUALITY_ID
    assert by_type["validated"]["metadata"]["requested_by"] == OPS_ID
    assert by_type["offered"]["metadata"]["requested_by"] == OPS_ID
    assert _ok(api.get(f"{API}/customer/jobs/{job_id}", headers=CUSTOMER))["stage"]["code"] == "completed"


def test_a_staff_member_with_both_roles_holds_each_explicitly(api: TestClient) -> None:
    both = bearer(entra_token(BOTH_OID))
    assert api.get(f"{OPS_API}/jobs", headers=both).status_code == 200
    # Authorized for quality (the job does not exist → 404, not 403).
    assert api.post(f"{API}/quality/jobs/no-such-job/review", headers=both, json={"result": "passed"}).status_code == 404
