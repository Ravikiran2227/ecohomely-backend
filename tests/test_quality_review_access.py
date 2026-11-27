"""Phase 2.1: the Quality Reviewer's access — scope, redaction, decisions.

Production-configured app (fake Firebase verifiers, the real Entra verifier on
test keys). Jobs reach QUALITY_REVIEW through the real production routes."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.base import Base
from app.db.session import Database
from app.main import create_app
from tests.conftest import bearer, make_settings
from tests.disposable_db import assert_disposable, disposable_postgres_url
from tests.production_auth import (
    BOTH_OID, OPS_ID, QUALITY_ID, UNMAPPED_OID, db_fingerprint, entra_token, ops, production_app, quality,
    seed_staff, upload_evidence, verifier,
)
from tests.test_e2e_booking_lifecycle import BOOKING, LAT, LNG, SERVICE_AT, TERRITORY, WORKER_ID, Clock, _ok, _schema
from tests.test_e2e_production_auth import CUSTOMER, CUSTOMER_TOKENS, WORKER, WORKER_TOKENS, _prepare

PG_URL = disposable_postgres_url()
API = "/api/v1"
QUALITY_API = f"{API}/quality"
PII = ("Asha Rao", "1 Test Street", str(LAT), str(LNG), "Ring twice.", "+91981110")


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 'quality.db'}")
    _schema(db)
    seed_staff(db)
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def api(database: Database, clock: Clock) -> Iterator[TestClient]:
    with production_app(database, worker_tokens=WORKER_TOKENS, customer_tokens=CUSTOMER_TOKENS,
                        now=lambda: clock.now) as client:
        _ok(client.post(f"{API}/customer/session", headers=CUSTOMER, json={"name": "Asha Rao"}), 201)
        _prepare(client)
        yield client


def _job(api: TestClient, clock: Clock, key: str, *, until: str = "quality_review") -> str:
    """A booking driven through the real production routes to [until]
    (`requested`, `evidence_submitted` or `quality_review`)."""
    clock.now = SERVICE_AT - timedelta(days=2)
    job_id = _ok(api.post(f"{API}/customer/jobs", headers={**CUSTOMER, "Idempotency-Key": key}, json=BOOKING),
                 201)["id"]
    if until == "requested":
        return job_id
    ops_api = f"{API}/operations"
    _ok(api.put(f"{ops_api}/jobs/{job_id}/territory", headers=ops(), json={"territory_id": TERRITORY}))
    _ok(api.post(f"{ops_api}/jobs/{job_id}/validate", headers=ops()))
    offer = _ok(api.post(f"{ops_api}/dispatch/jobs/{job_id}/offer", headers=ops(),
                         json={"valid_for_minutes": 30, "worker_id": WORKER_ID}))["offer"]["id"]
    _ok(api.post(f"{API}/worker/offers/{offer}/accept", headers=WORKER))
    jobs = f"{API}/worker/jobs/{job_id}"
    clock.now = SERVICE_AT
    _ok(api.post(f"{jobs}/start-journey", headers=WORKER))
    _ok(api.post(f"{jobs}/arrive", headers=WORKER, json={"latitude": LAT, "longitude": LNG, "accuracy_meters": 10}))
    _ok(api.post(f"{jobs}/confirm-scope", headers=WORKER))
    _ok(api.post(f"{jobs}/start", headers=WORKER))
    clock.now = SERVICE_AT + timedelta(minutes=100)
    evidence = upload_evidence(api, job_id, WORKER, now=clock.now, key=key)  # Phase 2.9A: uploads only
    items = _ok(api.get(f"{jobs}/checklist", headers=WORKER))["items"]
    _ok(api.post(f"{jobs}/checklist", headers=WORKER, json={"items": [{"item_id": i["id"], "completed": True}
                                                                       for i in items]}))
    _ok(api.post(f"{jobs}/evidence", headers=WORKER, json={"items": evidence}))
    if until == "evidence_submitted":
        return job_id
    _ok(api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER,
                 json={"decision": "declined", "reason": "The mirror was not cleaned."}))
    _ok(api.post(f"{API}/customer/jobs/{job_id}/confirmation", headers=CUSTOMER, json={"decision": "confirmed"}))
    return job_id


# --- Reading: scope and redaction ----------------------------------------------------------------------------

def test_the_reviewer_reads_the_queue_and_the_review_packet(api: TestClient, clock: Clock) -> None:
    job_id = _job(api, clock, "quality-read-0001")
    queue = _ok(api.get(f"{QUALITY_API}/jobs", headers=quality()))
    assert [item["job"]["id"] for item in queue["items"]] == [job_id]
    assert queue["items"][0]["review"]["status"] == "pending"

    packet = _ok(api.get(f"{QUALITY_API}/jobs/{job_id}", headers=quality()))
    assert packet["job"]["status"] == "quality_review" and packet["job"]["assigned_worker_id"] == WORKER_ID
    assert packet["job"]["area"] == BOOKING["area"]
    uploads = _ok(api.get(f"{API}/worker/jobs/{job_id}/evidence/uploads", headers=WORKER))["items"]
    assert {e["reference"] for e in packet["evidence"]} == {f"evidence:{u['id']}" for u in uploads}
    assert len(packet["evidence"]) == 2 and "mock://" not in json.dumps(packet)
    assert packet["checklist"] and all(item["is_completed"] for item in packet["checklist"])
    assert packet["confirmation"]["status"] == "confirmed"
    assert packet["review"]["status"] == "pending" and packet["issues"] == []
    types = [e["event_type"] for e in packet["history"]]
    assert "customer_declined" in types and types[-1] == "quality_review_started"


def test_the_packet_carries_no_unrestricted_customer_data(api: TestClient, clock: Clock) -> None:
    job_id = _job(api, clock, "quality-pii-00001")
    packet = _ok(api.get(f"{QUALITY_API}/jobs/{job_id}", headers=quality()))
    assert not {"customer_name", "customer_id", "address", "latitude", "longitude", "instructions"} & set(packet["job"])
    assert "customer_name" not in packet["confirmation"]
    assert all(e["actor_id"] is None for e in packet["history"] if e["actor_type"] == "customer")
    assert all(set(e["metadata"] or {}) <= {"reason"} for e in packet["history"])  # no arrival coordinates
    text = json.dumps(packet)
    assert not [value for value in PII if value in text]
    queue_text = json.dumps(_ok(api.get(f"{QUALITY_API}/jobs", headers=quality())))
    assert not [value for value in PII if value in queue_text]


@pytest.mark.parametrize("until", ["requested", "evidence_submitted"])
def test_jobs_outside_quality_review_are_not_readable(api: TestClient, clock: Clock, until: str) -> None:
    job_id = _job(api, clock, f"quality-out-{until[:9]}", until=until)
    assert api.get(f"{QUALITY_API}/jobs/{job_id}", headers=quality()).status_code == 404
    assert api.get(f"{QUALITY_API}/jobs/no-such-job", headers=quality()).status_code == 404
    assert job_id not in json.dumps(_ok(api.get(f"{QUALITY_API}/jobs", headers=quality())))
    # Not through another route either: Operations reads are not a Quality Reviewer's.
    assert api.get(f"{API}/operations/jobs/{job_id}", headers=quality()).status_code == 403
    assert api.get(f"{API}/operations/jobs/{job_id}/events", headers=quality()).status_code == 403


def test_only_quality_reviewers_read_quality_data(api: TestClient, clock: Clock) -> None:
    job_id = _job(api, clock, "quality-who-00001")
    for path in (f"{QUALITY_API}/jobs", f"{QUALITY_API}/jobs/{job_id}"):
        assert api.get(path, headers=ops()).status_code == 403  # Operations alone: no quality permission
        assert api.get(path, headers=bearer(entra_token(UNMAPPED_OID))).status_code == 403
        assert api.get(path, headers=WORKER).status_code == 401
        assert api.get(path, headers=CUSTOMER).status_code == 401
        assert api.get(path, headers=bearer("dev-quality:qa-1")).status_code == 401
        assert api.get(path, headers=bearer(entra_token(BOTH_OID))).status_code == 200  # explicitly granted both


# --- Deciding ------------------------------------------------------------------------------------------------

def test_a_pass_completes_the_job_attributed_to_the_reviewer(api: TestClient, database: Database,
                                                              clock: Clock) -> None:
    job_id = _job(api, clock, "quality-pass-0001")
    before = _ok(api.get(f"{API}/operations/jobs/{job_id}/events", headers=ops()))["items"]
    result = _ok(api.post(f"{QUALITY_API}/jobs/{job_id}/review", headers=quality(),
                          json={"result": "passed", "reason": "All rooms checked."}))
    assert result["job"]["status"] == "completed" and result["issue"] is None
    assert result["review"]["status"] == "passed" and result["review"]["reviewer_id"] == QUALITY_ID
    assert not [value for value in PII if value in json.dumps(result)]
    after = _ok(api.get(f"{API}/operations/jobs/{job_id}/events", headers=ops()))["items"]
    assert after[:len(before)] == before  # append-only: the earlier history is untouched
    assert [(e["event_type"], e["from_status"], e["to_status"], e["actor_type"], e["actor_id"])
            for e in after[len(before):]] == [("quality_passed", "quality_review", "completed", "quality_reviewer",
                                                QUALITY_ID)]
    assert _ok(api.get(f"{API}/worker/capacity", headers=WORKER))["current_workload"] == 0
    # Decided once: a second decision is refused and changes nothing.
    snapshot = db_fingerprint(database)
    assert api.post(f"{QUALITY_API}/jobs/{job_id}/review", headers=quality(),
                    json={"result": "failed", "reason": "x"}).status_code == 409
    assert db_fingerprint(database) == snapshot
    # The decided review stays readable (decisions and history).
    packet = _ok(api.get(f"{QUALITY_API}/jobs/{job_id}", headers=quality()))
    assert packet["review"]["status"] == "passed" and packet["history"][-1]["event_type"] == "quality_passed"


def test_a_failure_follows_the_existing_re_clean_required_rules(api: TestClient, clock: Clock) -> None:
    job_id = _job(api, clock, "quality-fail-0001")
    assert api.post(f"{QUALITY_API}/jobs/{job_id}/review", headers=quality(),
                    json={"result": "failed"}).status_code == 422  # a reason is required
    result = _ok(api.post(f"{QUALITY_API}/jobs/{job_id}/review", headers=quality(),
                          json={"result": "failed", "reason": "Grout not cleaned."}))
    assert result["job"]["status"] == "re_clean_required"
    assert result["issue"]["status"] == "open" and result["issue"]["issue_type"] == "re_clean_required"
    assert result["issue"]["description"] == "Grout not cleaned."
    events = _ok(api.get(f"{API}/operations/jobs/{job_id}/events", headers=ops()))["items"]
    failed = events[-1]
    assert (failed["event_type"], failed["to_status"], failed["actor_id"]) == ("quality_failed", "re_clean_required",
                                                                               QUALITY_ID)
    assert failed["metadata"]["reason"] == "Grout not cleaned."
    packet = _ok(api.get(f"{QUALITY_API}/jobs/{job_id}", headers=quality()))
    assert [i["id"] for i in packet["issues"]] == [result["issue"]["id"]]
    # The worker sees the outcome on their job; RE_CLEAN_REQUIRED is not counted as open work.
    assert _ok(api.get(f"{API}/worker/jobs/{job_id}", headers=WORKER))["status"] == "re_clean_required"
    assert _ok(api.get(f"{API}/worker/capacity", headers=WORKER))["current_workload"] == 0


def test_nobody_else_can_decide_and_refusals_change_nothing(api: TestClient, database: Database,
                                                            clock: Clock) -> None:
    job_id = _job(api, clock, "quality-deny-0001")
    review = f"{QUALITY_API}/jobs/{job_id}/review"
    snapshot = db_fingerprint(database)
    assert api.post(review, headers=ops(), json={"result": "passed"}).status_code == 403
    for headers in (WORKER, CUSTOMER, bearer("dev-quality:qa-1"), bearer(f"dev:{WORKER_ID}:employee")):
        assert api.post(review, headers=headers, json={"result": "passed"}).status_code == 401
    assert api.post(review, headers=bearer(entra_token(UNMAPPED_OID)), json={"result": "passed"}).status_code == 403
    # Workers have no route to approve their own work at all.
    assert api.post(f"{API}/worker/jobs/{job_id}/quality-review", headers=WORKER,
                    json={"result": "passed"}).status_code == 405
    assert db_fingerprint(database) == snapshot


def test_the_reviewer_cannot_bypass_the_state_machine(api: TestClient, database: Database, clock: Clock) -> None:
    job_id = _job(api, clock, "quality-skip-0001", until="evidence_submitted")  # no review yet
    snapshot = db_fingerprint(database)
    assert api.post(f"{QUALITY_API}/jobs/{job_id}/review", headers=quality(),
                    json={"result": "passed"}).status_code == 404
    assert db_fingerprint(database) == snapshot


# --- Who am I ------------------------------------------------------------------------------------------------

def test_staff_me_reports_the_backend_grants(api: TestClient) -> None:
    for headers, staff_id, roles in ((ops(), OPS_ID, ["operations"]), (quality(), QUALITY_ID, ["quality_reviewer"])):
        me = _ok(api.get(f"{API}/staff/me", headers=headers))  # T2-M2 (owner-approved edit): E-27 adds fields
        assert (me["staff_id"], me["roles"]) == (staff_id, roles)
    assert _ok(api.get(f"{API}/staff/me", headers=bearer(entra_token(BOTH_OID))))["roles"] == [
        "operations", "quality_reviewer"]
    assert api.get(f"{API}/staff/me", headers=bearer(entra_token(UNMAPPED_OID, roles=["operations"]))).status_code == 403
    for headers in ({}, WORKER, bearer("dev-operations:ops-1")):
        assert api.get(f"{API}/staff/me", headers=headers).status_code == 401


def test_development_quality_reads_use_dev_tokens_only(database: Database, clock: Clock) -> None:
    app = create_app(make_settings(app_env="development", enable_dev_auth=True), database=database,
                     staff_verifier=verifier())
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get(f"{API}/dev/quality/jobs", headers=bearer("dev-quality:qa-1")).status_code == 200
        assert client.get(f"{API}/dev/quality/jobs", headers=bearer("dev-operations:ops-1")).status_code == 403
        assert client.get(f"{API}/dev/quality/jobs", headers=quality()).status_code == 401
        assert client.get(f"{API}/dev/staff/me", headers=bearer("dev-quality:qa-1")).json() == {
            "staff_id": "qa-1", "roles": ["quality_reviewer"]}
        assert client.get(f"{API}/dev/staff/me", headers=bearer("dev-customer-account:c-1")).status_code == 403
