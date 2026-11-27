"""Phase 2.5B: the evidence upload lifecycle through the REAL HTTP routes —
intent, signed upload, server finalisation, submission, quality pass and
audited signed reads — with an in-memory TEST storage double
(`tests/evidence_fakes.py`). Nothing here proves a real provider works.

Covered: authorization (other worker, other job, wrong status, staff and
customer realms), validation, idempotent retries, duplicate detection,
expiry, storage failures (fail closed), tampered objects, the
EVIDENCE_STORAGE_REQUIRED gate, the re-clean gate, audit rows, and that no
signed URL or storage key leaks into responses or logs.

Always runs on file-backed SQLite; also on PostgreSQL when
`ECOHOMELY_TEST_POSTGRES_URL` points at a DISPOSABLE database (its schema is
dropped and recreated)."""

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.db.base import Base
from app.db.session import Database
from app.evidence.models import EvidenceAccessLog, EvidenceUpload
from app.jobs.completion_models import JobEvidence, QualityIssue, QualityReview
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.main import create_app
from app.workers.models import Worker
from tests.conftest import bearer, make_settings
from tests.disposable_db import assert_disposable, disposable_postgres_url
from tests.evidence_fakes import InMemoryEvidenceStorage, SignedUrlRejected, jpeg_bytes, png_bytes

PG_URL = disposable_postgres_url()
API = "/api/v1"
WORKER_ID, OTHER_WORKER_ID = "w-ev", "w-ev-other"
WORKER = bearer(f"dev:{WORKER_ID}:employee")
OTHER_WORKER = bearer(f"dev:{OTHER_WORKER_ID}:employee")
QUALITY = bearer("dev-quality:qa-ev")
OPS = bearer("dev-operations:ops-ev")
T0 = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass
class Env:
    client: TestClient
    storage: InMemoryEvidenceStorage
    database: Database
    clock: Clock
    responses: list[str]

    def post(self, path: str, headers: dict[str, str] | None = WORKER, **kwargs: Any) -> Any:
        response = self.client.post(f"{API}{path}", headers=headers, **kwargs)
        self.responses.append(response.text)
        return response

    def get(self, path: str, headers: dict[str, str] | None = WORKER) -> Any:
        response = self.client.get(f"{API}{path}", headers=headers)
        self.responses.append(response.text)
        return response


@pytest.fixture(params=["sqlite", "postgres"])
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    if request.param == "postgres":
        if not PG_URL:
            pytest.skip("set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
        db = Database(PG_URL)
    else:
        db = Database(f"sqlite:///{tmp_path / 'evidence.db'}")
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        for worker_id in (WORKER_ID, OTHER_WORKER_ID):
            session.add(Worker(id=worker_id, workforce_type="employee", name=f"Ravi {worker_id}",
                               phone=f"+9190000{worker_id[-5:].replace('-', '0')}", service_category="Cleaning",
                               active=True))
    yield db
    assert_disposable(db.engine)
    Base.metadata.drop_all(db.engine)
    db.dispose()


def _app(database: Database, storage: InMemoryEvidenceStorage | None, clock: Clock, **settings: Any) -> Any:
    app = create_app(make_settings(**settings), database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider(), evidence_storage=storage)
    app.dependency_overrides[get_now] = lambda: clock.now
    return app


def _env(database: Database, *, storage: InMemoryEvidenceStorage | None = None, **settings: Any) -> Iterator[Env]:
    storage = storage if storage is not None else InMemoryEvidenceStorage()
    clock = Clock()
    with TestClient(_app(database, storage, clock, **settings), raise_server_exceptions=False) as client:
        yield Env(client, storage, database, clock, [])


@pytest.fixture
def env(database: Database) -> Iterator[Env]:
    yield from _env(database)


@pytest.fixture
def strict_env(database: Database) -> Iterator[Env]:
    """EVIDENCE_STORAGE_REQUIRED on (test environment, injected storage)."""
    yield from _env(database, evidence_storage_required=True)


def add_job(db: Database, job_id: str, *, status: str = "in_progress", worker_id: str = WORKER_ID,
            re_clean_of: str | None = None, issue_id: str | None = None) -> None:
    with db.session_factory() as session, session.begin():
        session.add(Job(id=job_id, customer_name="C", service_category="Cleaning", package_name="Deep Home Cleaning",
                        address="1 Test Street", area="Indiranagar", latitude=12.97, longitude=77.59,
                        scheduled_at=T0, estimated_duration_minutes=60, priority="normal", status=status,
                        assigned_worker_id=worker_id, re_clean_of_job_id=re_clean_of, re_clean_issue_id=issue_id))


def intent(env: Env, job_id: str, type_: str, cid: str, *, data: bytes | None = None,
           content_type: str = "image/jpeg", headers: dict[str, str] | None = WORKER, **extra: Any) -> Any:
    size = len(data) if data is not None else 1000
    return env.post(f"/worker/jobs/{job_id}/evidence/uploads", headers=headers,
                    json={"client_upload_id": cid, "type": type_, "content_type": content_type,
                          "size_bytes": size, **extra})


def upload_photo(env: Env, job_id: str, type_: str, data: bytes, cid: str,
                 content_type: str = "image/jpeg") -> dict[str, Any]:
    created = intent(env, job_id, type_, cid, data=data, content_type=content_type)
    assert created.status_code == 201, created.text
    env.storage.client_put(created.json()["upload_request"], data, now=env.clock.now)
    done = env.post(f"/worker/jobs/{job_id}/evidence/uploads/{created.json()['upload']['id']}/complete")
    assert done.status_code == 200, done.text
    return done.json()["upload"]


def complete_checklist(env: Env, job_id: str) -> None:
    items = env.get(f"/worker/jobs/{job_id}/checklist").json()["items"]
    response = env.post(f"/worker/jobs/{job_id}/checklist",
                        json={"items": [{"item_id": i["id"], "completed": True} for i in items]})
    assert response.status_code == 200, response.text


def submit(env: Env, job_id: str, items: list[dict[str, Any]], headers: dict[str, str] = WORKER) -> Any:
    return env.post(f"/worker/jobs/{job_id}/evidence", headers=headers, json={"items": items})


def to_review(env: Env, job_id: str) -> None:
    confirmed = env.post(f"/dev/customer/jobs/{job_id}/confirmation", headers=bearer(f"dev-customer:{job_id}"),
                         json={"decision": "confirmed"})
    assert confirmed.status_code == 200, confirmed.text


def review(env: Env, job_id: str, result: str = "passed") -> Any:
    body = {"result": result} if result == "passed" else {"result": result, "reason": "Not clean."}
    return env.post(f"/dev/quality/jobs/{job_id}/review", headers=QUALITY, json=body)


def stored_job_to_review(env: Env, job_id: str, *, photos: bool = True, **job: Any) -> list[dict[str, Any]]:
    """Drives a job from IN_PROGRESS to QUALITY_REVIEW with verified photos
    (or `mock://` references when `photos` is False)."""
    add_job(env.database, job_id, **job)
    if photos:
        before = upload_photo(env, job_id, "before", jpeg_bytes(color=(1, 2, 3)), f"{job_id}-before")
        after = upload_photo(env, job_id, "after", jpeg_bytes(color=(200, 210, 220)), f"{job_id}-after")
        items = [{"type": "before", "upload_id": before["id"]}, {"type": "after", "upload_id": after["id"]}]
    else:
        items = [{"type": "before", "reference": "mock://before-1"}, {"type": "after", "reference": "mock://after-1"}]
    complete_checklist(env, job_id)
    submitted = submit(env, job_id, items)
    assert submitted.status_code == 200, submitted.text
    to_review(env, job_id)
    return submitted.json()["evidence"]


def counts(db: Database) -> tuple[int, int, int, int]:
    with db.session_factory() as session:
        return (session.scalar(select(func.count()).select_from(EvidenceUpload)) or 0,
                session.scalar(select(func.count()).select_from(EvidenceAccessLog)) or 0,
                session.scalar(select(func.count()).select_from(JobEvidence)) or 0,
                session.scalar(select(func.count()).select_from(JobEvent)) or 0)


def audit(db: Database, job_id: str) -> list[tuple[str, str, str | None]]:
    with db.session_factory() as session:
        return [tuple(r) for r in session.execute(  # type: ignore[misc]
            select(EvidenceAccessLog.action, EvidenceAccessLog.actor_type, EvidenceAccessLog.actor_id)
            .where(EvidenceAccessLog.job_id == job_id).order_by(EvidenceAccessLog.id)).all()]


def job_status(db: Database, job_id: str) -> str:
    with db.session_factory() as session:
        return session.get(Job, job_id).status  # type: ignore[union-attr]


# --- Happy path ------------------------------------------------------------------------------------------------


def test_upload_verify_submit_and_read_back(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    add_job(env.database, "job-1")
    before = upload_photo(env, "job-1", "before", jpeg_bytes(color=(1, 2, 3)), "cid-before-1")
    after = upload_photo(env, "job-1", "after", png_bytes(), "cid-after-1", content_type="image/png")
    for upload in (before, after):
        assert upload["status"] == "verified" and upload["content_type"] == "image/jpeg"
        assert upload["width_px"] == 640 and upload["height_px"] == 480 and upload["submitted"] is False
    # The processed JPEG is stored; the incoming object is gone.
    keys = set(env.storage.objects)
    assert keys == {f"evidence/job-1/{before['id']}.jpg", f"evidence/job-1/{after['id']}.jpg"}

    listed = env.get("/worker/jobs/job-1/evidence/uploads").json()["items"]
    # Same (frozen) creation time: ordered by id, so compare without order.
    assert sorted(u["id"] for u in listed) == sorted([before["id"], after["id"]])

    complete_checklist(env, "job-1")
    submitted = submit(env, "job-1", [{"type": "before", "upload_id": before["id"], "note": "Kitchen"},
                                      {"type": "after", "upload_id": after["id"]}])
    assert submitted.status_code == 200, submitted.text
    evidence = submitted.json()["evidence"]
    assert [e["reference"] for e in evidence] == [f"evidence:{before['id']}", f"evidence:{after['id']}"]
    assert all(e["captured_at"] == T0.isoformat() for e in evidence)  # the server's verification time
    assert submitted.json()["job"]["status"] == "evidence_submitted"
    assert all(u["submitted"] for u in env.get("/worker/jobs/job-1/evidence/uploads").json()["items"])

    access = env.post(f"/worker/jobs/job-1/evidence/{evidence[0]['id']}/access")
    assert access.status_code == 200 and access.json()["content_type"] == "image/jpeg"
    assert access.json()["expires_at"] == (T0 + timedelta(seconds=300)).isoformat()
    photo = env.storage.client_get(access.json()["url"], now=env.clock.now)
    assert photo.startswith(b"\xff\xd8\xff")

    assert audit(env.database, "job-1") == [
        ("upload_intent_issued", "worker", WORKER_ID), ("upload_verified", "worker", WORKER_ID),
        ("incoming_deleted", "worker", WORKER_ID),
        ("upload_intent_issued", "worker", WORKER_ID), ("upload_verified", "worker", WORKER_ID),
        ("incoming_deleted", "worker", WORKER_ID),
        ("signed_read_issued", "worker", WORKER_ID)]
    # Audit is separate: the job timeline has only the existing lifecycle events.
    with env.database.session_factory() as session:
        types = list(session.scalars(select(JobEvent.event_type).where(JobEvent.job_id == "job-1")))
    assert types == ["checklist_completed", "evidence_submitted"]

    # No storage key leaks into a response, no signed URL into a log or the audit.
    for text in env.responses:
        assert "incoming/" not in text and "evidence/job-1" not in text
    assert "storage.test" not in caplog.text and "incoming/" not in caplog.text
    with env.database.session_factory() as session:
        details = json.dumps([row.details for row in session.scalars(select(EvidenceAccessLog))])
    assert "storage.test" not in details and "evidence/" not in details


@pytest.mark.parametrize("status", ["scope_confirmed", "in_progress", "checklist_completed"])
def test_uploads_are_allowed_in_the_three_approved_statuses(env: Env, status: str) -> None:
    add_job(env.database, "job-s", status=status)
    assert upload_photo(env, "job-s", "before", jpeg_bytes(), "cid-status-1")["status"] == "verified"


@pytest.mark.parametrize("status", ["assigned", "accepted", "en_route", "arrived", "evidence_submitted",
                                    "quality_review", "completed", "re_clean_required"])
def test_uploads_are_refused_in_every_other_status(env: Env, status: str) -> None:
    add_job(env.database, "job-s", status=status)
    response = intent(env, "job-s", "before", "cid-status-1")
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "job_not_accepting_evidence", "current_status": status}
    assert counts(env.database)[0] == 0


# --- Authorization -----------------------------------------------------------------------------------------------


def test_other_workers_cannot_touch_a_jobs_uploads(env: Env) -> None:
    add_job(env.database, "job-1")
    add_job(env.database, "job-2")
    upload = upload_photo(env, "job-1", "before", jpeg_bytes(), "cid-auth-1")
    assert intent(env, "job-1", "before", "cid-auth-2", headers=OTHER_WORKER).status_code == 403
    assert env.post(f"/worker/jobs/job-1/evidence/uploads/{upload['id']}/complete",
                    headers=OTHER_WORKER).status_code == 403
    assert env.get("/worker/jobs/job-1/evidence/uploads", headers=OTHER_WORKER).status_code == 403
    # Another job's upload under the caller's own job: not found (not disclosed).
    assert env.post(f"/worker/jobs/job-2/evidence/uploads/{upload['id']}/complete").status_code == 404
    assert intent(env, "job-missing", "before", "cid-auth-3").status_code == 404
    assert intent(env, "job-1", "before", "cid-auth-4", headers=None).status_code == 401
    assert intent(env, "job-1", "before", "cid-auth-5", headers=QUALITY).status_code == 401


def test_staff_and_customer_principals_cannot_upload(env: Env) -> None:
    add_job(env.database, "job-1")
    for headers in (QUALITY, OPS, bearer("dev-customer:job-1")):
        assert intent(env, "job-1", "before", "cid-staff-1", headers=headers).status_code in (401, 403)
    assert counts(env.database)[0] == 0


def test_signed_reads_follow_role_boundaries_and_are_audited(env: Env) -> None:
    evidence = stored_job_to_review(env, "job-r")
    stored_job_to_review(env, "job-x", photos=False)
    evidence_id = evidence[0]["id"]

    assert env.post(f"/worker/jobs/job-r/evidence/{evidence_id}/access", headers=OTHER_WORKER).status_code == 403
    assert env.post(f"/dev/quality/jobs/job-r/evidence/{evidence_id}/access", headers=QUALITY).status_code == 200
    assert env.post(f"/dev/operations/jobs/job-r/evidence/{evidence_id}/access", headers=OPS).status_code == 200
    # Wrong role on each staff route; a customer has no photo access at all.
    assert env.post(f"/dev/quality/jobs/job-r/evidence/{evidence_id}/access", headers=OPS).status_code == 403
    assert env.post(f"/dev/operations/jobs/job-r/evidence/{evidence_id}/access", headers=QUALITY).status_code == 403
    for path in (f"/dev/quality/jobs/job-r/evidence/{evidence_id}/access",
                 f"/dev/operations/jobs/job-r/evidence/{evidence_id}/access",
                 f"/worker/jobs/job-r/evidence/{evidence_id}/access"):
        assert env.post(path, headers=bearer("dev-customer:job-r")).status_code in (401, 403)
    # Evidence of another job under this job's path: not found.
    other = env.get("/worker/jobs/job-x/evidence").json()["items"][0]["id"]
    assert env.post(f"/dev/operations/jobs/job-r/evidence/{other}/access", headers=OPS).status_code == 404
    # A legacy placeholder has no photo.
    placeholder = env.post(f"/dev/operations/jobs/job-x/evidence/{other}/access", headers=OPS)
    assert placeholder.status_code == 409
    assert placeholder.json()["error"]["details"] == {"reason": "evidence_not_viewable"}

    reads = [a for a in audit(env.database, "job-r") if a[0] == "signed_read_issued"]
    assert reads == [("signed_read_issued", "quality_reviewer", "qa-ev"),
                     ("signed_read_issued", "operations", "ops-ev")]


def test_quality_reviewers_read_photos_only_for_jobs_with_a_review(env: Env) -> None:
    add_job(env.database, "job-q")
    before = upload_photo(env, "job-q", "before", jpeg_bytes(color=(5, 5, 5)), "cid-q-before")
    after = upload_photo(env, "job-q", "after", jpeg_bytes(color=(250, 250, 250)), "cid-q-after")
    complete_checklist(env, "job-q")
    evidence = submit(env, "job-q", [{"type": "before", "upload_id": before["id"]},
                                     {"type": "after", "upload_id": after["id"]}]).json()["evidence"]
    path = f"/dev/quality/jobs/job-q/evidence/{evidence[0]['id']}/access"
    assert env.post(path, headers=QUALITY).status_code == 404  # no review yet: outside the reviewer's scope
    to_review(env, "job-q")
    assert env.post(path, headers=QUALITY).status_code == 200


def test_signed_read_urls_expire(env: Env) -> None:
    evidence = stored_job_to_review(env, "job-e")
    url = env.post(f"/dev/operations/jobs/job-e/evidence/{evidence[0]['id']}/access", headers=OPS).json()["url"]
    env.storage.client_get(url, now=env.clock.now + timedelta(seconds=299))
    with pytest.raises(SignedUrlRejected, match="expired"):
        env.storage.client_get(url, now=env.clock.now + timedelta(seconds=300))


# --- Validation and idempotency -------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"content_type": "image/heic"}, {"content_type": "image/gif"}, {"content_type": "application/pdf"},
    {"size_bytes": 0}, {"size_bytes": -5}, {"client_upload_id": "short"}, {"client_upload_id": "bad id with spaces"},
    {"type": "selfie"}, {"status": "verified"}, {"sha256": "0" * 64}, {"storage_key": "evidence/x.jpg"},
])
def test_invalid_intents_are_rejected_and_the_client_cannot_claim_verification(env: Env, body: dict) -> None:
    add_job(env.database, "job-1")
    payload = {"client_upload_id": "cid-valid-1", "type": "before", "content_type": "image/jpeg",
               "size_bytes": 1000, **body}
    assert env.post("/worker/jobs/job-1/evidence/uploads", json=payload).status_code == 422
    assert counts(env.database)[0] == 0


def test_oversized_intent_is_refused(env: Env) -> None:
    add_job(env.database, "job-1")
    response = intent(env, "job-1", "before", "cid-big-1", size_bytes=10 * 1024 * 1024 + 1)
    assert response.status_code == 422
    assert response.json()["error"]["details"]["reason"] == "file_too_large"


def test_intent_retries_are_idempotent(env: Env) -> None:
    add_job(env.database, "job-1")
    first = intent(env, "job-1", "before", "cid-retry-1").json()
    again = intent(env, "job-1", "before", "cid-retry-1")
    assert again.status_code == 201 and again.json()["upload"]["id"] == first["upload"]["id"]
    assert again.json()["upload_request"]["url"] != first["upload_request"]["url"]  # a fresh signed URL
    conflict = intent(env, "job-1", "after", "cid-retry-1")
    assert conflict.status_code == 409 and conflict.json()["error"]["details"]["reason"] == "idempotency_conflict"
    assert counts(env.database)[0] == 1
    # After verification a repeat returns the upload without a new URL.
    data = jpeg_bytes()
    created = intent(env, "job-1", "after", "cid-retry-2", data=data).json()
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)
    env.post(f"/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete")
    repeat = intent(env, "job-1", "after", "cid-retry-2", data=data).json()
    assert repeat["upload"]["status"] == "verified" and repeat["upload_request"] is None


def test_completion_is_idempotent_and_waits_for_the_upload(env: Env) -> None:
    add_job(env.database, "job-1")
    data = jpeg_bytes()
    created = intent(env, "job-1", "before", "cid-complete-1", data=data).json()
    path = f"/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete"
    missing = env.post(path)
    assert missing.status_code == 409 and missing.json()["error"]["details"]["reason"] == "upload_not_found"
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)
    first, second = env.post(path).json(), env.post(path).json()
    assert first == second and first["upload"]["status"] == "verified"
    assert [a[0] for a in audit(env.database, "job-1")].count("upload_verified") == 1


def test_upload_limit_per_job(database: Database) -> None:
    for env in _env(database, evidence_max_uploads_per_job=2):
        add_job(database, "job-1")
        assert intent(env, "job-1", "before", "cid-limit-1").status_code == 201
        assert intent(env, "job-1", "after", "cid-limit-2").status_code == 201
        third = intent(env, "job-1", "other", "cid-limit-3")
        assert third.status_code == 409 and third.json()["error"]["details"]["reason"] == "upload_limit_reached"


# --- Rejections, duplicates, expiry -------------------------------------------------------------------------------


@pytest.mark.parametrize("data, declared, reason", [
    (jpeg_bytes()[:800], "image/jpeg", "corrupted_image"),
    (b"\x00\x00\x00\x18ftypheic" + b"\x00" * 600, "image/jpeg", "unsupported_format"),
    (png_bytes(), "image/jpeg", "content_type_mismatch"),
    (jpeg_bytes((200, 200)), "image/jpeg", "image_too_small"),
])
def test_bad_uploads_are_rejected_recorded_and_quarantined(env: Env, data: bytes, declared: str, reason: str) -> None:
    add_job(env.database, "job-1")
    created = intent(env, "job-1", "before", "cid-bad-1", data=data, content_type=declared).json()
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)
    done = env.post(f"/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete").json()["upload"]
    assert done["status"] == "rejected" and done["rejected_reason"] == reason
    # Phase 2.5C: nothing stored as evidence; the raw object stays in the private
    # holding area (quarantine) until the raw cleanup removes it.
    assert set(env.storage.objects) == {f"incoming/job-1/{done['id']}"}
    assert audit(env.database, "job-1")[-1][0] == "upload_rejected"


def test_an_upload_larger_than_the_limit_is_rejected_at_completion(database: Database) -> None:
    for env in _env(database, evidence_upload_max_bytes=2048):
        add_job(database, "job-1")
        created = intent(env, "job-1", "before", "cid-large-1", data=b"x" * 100).json()
        env.storage.client_put(created["upload_request"], jpeg_bytes(), now=env.clock.now)  # larger than declared
        done = env.post(f"/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete").json()
        assert done["upload"]["rejected_reason"] == "file_too_large"


def test_identical_photos_are_rejected_within_a_job_only(env: Env) -> None:
    add_job(env.database, "job-1")
    add_job(env.database, "job-2")
    photo = jpeg_bytes(color=(9, 9, 9))
    assert upload_photo(env, "job-1", "before", photo, "cid-dup-1")["status"] == "verified"
    duplicate = upload_photo(env, "job-1", "after", photo, "cid-dup-2")
    assert duplicate["status"] == "rejected" and duplicate["rejected_reason"] == "duplicate_content"
    assert upload_photo(env, "job-2", "before", photo, "cid-dup-3")["status"] == "verified"


def test_pending_uploads_expire(env: Env) -> None:
    add_job(env.database, "job-1")
    data = jpeg_bytes()
    created = intent(env, "job-1", "before", "cid-exp-1", data=data).json()
    with pytest.raises(SignedUrlRejected, match="expired"):  # the signed PUT lives 10 minutes
        env.storage.client_put(created["upload_request"], data, now=env.clock.now + timedelta(minutes=10))
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)
    env.clock.advance(hours=1)
    done = env.post(f"/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete").json()["upload"]
    assert done["status"] == "expired"
    assert intent(env, "job-1", "before", "cid-exp-1", data=data).json()["upload_request"] is None
    assert audit(env.database, "job-1")[-1][0] == "upload_expired"


# --- Storage failures fail closed ----------------------------------------------------------------------------------


def test_no_configured_storage_answers_503(database: Database) -> None:
    clock = Clock()
    with TestClient(_app(database, None, clock), raise_server_exceptions=False) as client:
        add_job(database, "job-1")
        response = client.post(f"{API}/worker/jobs/job-1/evidence/uploads", headers=WORKER,
                               json={"client_upload_id": "cid-none-1", "type": "before",
                                     "content_type": "image/jpeg", "size_bytes": 1000})
        assert response.status_code == 503
        assert response.json()["error"]["details"] == {"reason": "evidence_storage_unavailable"}
        assert client.post(f"{API}/worker/jobs/job-1/evidence/uploads", json={}).status_code == 401


def test_storage_outages_never_produce_verified_evidence(env: Env) -> None:
    add_job(env.database, "job-1")
    env.storage.available = False
    assert intent(env, "job-1", "before", "cid-down-1").status_code == 503
    assert counts(env.database)[0] == 0  # nothing written
    env.storage.available = True
    data = jpeg_bytes()
    created = intent(env, "job-1", "before", "cid-down-2", data=data).json()
    env.storage.client_put(created["upload_request"], data, now=env.clock.now)
    path = f"/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete"

    for breakage in ("available", "fail_writes", "drop_writes"):
        setattr(env.storage, breakage, breakage != "available")
        response = env.post(path)
        assert response.status_code == 503, breakage
        setattr(env.storage, breakage, breakage == "available")
        with env.database.session_factory() as session:
            assert session.get(EvidenceUpload, created["upload"]["id"]).status == "pending"  # type: ignore[union-attr]
    assert env.post(path).json()["upload"]["status"] == "verified"  # the retry succeeds


# --- Submission -------------------------------------------------------------------------------------------------------


def test_submission_accepts_only_this_jobs_own_verified_uploads(env: Env) -> None:
    add_job(env.database, "job-1")
    add_job(env.database, "job-2")
    add_job(env.database, "job-3", worker_id=OTHER_WORKER_ID)
    before = upload_photo(env, "job-1", "before", jpeg_bytes(color=(1, 1, 1)), "cid-sub-1")
    after = upload_photo(env, "job-1", "after", jpeg_bytes(color=(2, 2, 2)), "cid-sub-2")
    pending = intent(env, "job-1", "after", "cid-sub-3").json()["upload"]
    elsewhere = upload_photo(env, "job-2", "after", jpeg_bytes(color=(3, 3, 3)), "cid-sub-4")
    complete_checklist(env, "job-1")

    def refused(items: list[dict[str, Any]]) -> dict[str, Any]:
        response = submit(env, "job-1", items)
        assert response.status_code == 422, response.text
        return response.json()["error"]

    b = {"type": "before", "upload_id": before["id"]}
    assert refused([b, {"type": "after", "upload_id": pending["id"]}])["details"]["invalid_upload_ids"] == [
        pending["id"]]
    assert refused([b, {"type": "after", "upload_id": elsewhere["id"]}])["details"]["invalid_upload_ids"] == [
        elsewhere["id"]]
    assert refused([b, {"type": "after", "upload_id": before["id"]}])["details"]["repeated_upload_ids"] == [
        before["id"]]
    assert refused([{"type": "after", "upload_id": before["id"]},  # declared as after, uploaded as before
                    {"type": "before", "upload_id": after["id"]}])["details"]["reason"] == "invalid_evidence_upload"
    for bad in ({"type": "after", "reference": f"evidence:{after['id']}"},   # reserved namespace
                {"type": "after", "reference": "EVIDENCE:x"},
                {"type": "after", "upload_id": after["id"], "captured_at": "2020-01-01T00:00:00Z"},
                {"type": "after", "upload_id": after["id"], "reference": "mock://x"},
                {"type": "after"}):
        refused([b, bad])
    assert job_status(env.database, "job-1") == "checklist_completed"
    assert counts(env.database)[2] == 0
    # Another worker's job: the existing ownership rule (403) applies first.
    assert submit(env, "job-3", [b, {"type": "after", "upload_id": after["id"]}]).status_code == 403

    assert submit(env, "job-1", [b, {"type": "after", "upload_id": after["id"]}]).status_code == 200
    assert job_status(env.database, "job-1") == "evidence_submitted"


def test_legacy_placeholder_submission_still_works_with_the_requirement_off(env: Env) -> None:
    """Development/test behaviour is preserved: EVIDENCE_STORAGE_REQUIRED is off
    by default, `mock://` references are stored and a first visit may pass."""
    stored_job_to_review(env, "job-legacy", photos=False)
    assert review(env, "job-legacy").status_code == 200
    assert job_status(env.database, "job-legacy") == "completed"


# --- EVIDENCE_STORAGE_REQUIRED (U7) -------------------------------------------------------------------------------


def test_required_mode_refuses_placeholder_submissions(strict_env: Env) -> None:
    add_job(strict_env.database, "job-1")
    before = upload_photo(strict_env, "job-1", "before", jpeg_bytes(color=(4, 4, 4)), "cid-req-1")
    complete_checklist(strict_env, "job-1")
    response = submit(strict_env, "job-1", [{"type": "before", "upload_id": before["id"]},
                                            {"type": "after", "reference": "mock://after-1"}])
    assert response.status_code == 422
    assert response.json()["error"]["details"] == {"reason": "placeholder_evidence_not_accepted"}
    assert job_status(strict_env.database, "job-1") == "checklist_completed"


def test_required_mode_gates_every_jobs_pass_on_intact_stored_photos(strict_env: Env) -> None:
    evidence = stored_job_to_review(strict_env, "job-ok")
    assert review(strict_env, "job-ok").status_code == 200
    assert job_status(strict_env.database, "job-ok") == "completed"

    stored_job_to_review(strict_env, "job-tampered")
    upload_id = next(u for u in strict_env.get("/worker/jobs/job-tampered/evidence/uploads").json()["items"])["id"]
    strict_env.storage.tamper(f"evidence/job-tampered/{upload_id}.jpg", jpeg_bytes(color=(66, 66, 66)))
    before = counts(strict_env.database)
    refused = review(strict_env, "job-tampered")
    assert refused.status_code == 409 and refused.json()["error"]["details"]["reason"] == "evidence_not_verifiable"
    assert counts(strict_env.database) == before and job_status(strict_env.database, "job-tampered") == "quality_review"

    stored_job_to_review(strict_env, "job-down")
    strict_env.storage.available = False
    down = review(strict_env, "job-down")
    assert down.status_code == 503 and down.json()["error"]["details"] == {"reason": "evidence_storage_unavailable"}
    assert job_status(strict_env.database, "job-down") == "quality_review"
    strict_env.storage.available = True
    assert review(strict_env, "job-down", "failed").status_code == 200  # a fail is always allowed
    assert evidence  # the first job's evidence was linked


def test_deleted_stored_object_cannot_pass(strict_env: Env) -> None:
    stored_job_to_review(strict_env, "job-gone")
    strict_env.storage.objects.clear()
    assert review(strict_env, "job-gone").status_code == 409


# --- Re-clean gate with persisted evidence -------------------------------------------------------------------------


def _re_clean_follow_up(env: Env, job_id: str, *, photos: bool) -> None:
    add_job(env.database, f"{job_id}-parent", status="re_clean_required")
    with env.database.session_factory() as session, session.begin():
        session.add(QualityIssue(id=f"{job_id}-issue", job_id=f"{job_id}-parent", issue_type="re_clean_required",
                                 status="open", description="Streaks", created_at=T0, updated_at=T0))
    stored_job_to_review(env, job_id, photos=photos, re_clean_of=f"{job_id}-parent", issue_id=f"{job_id}-issue")


def test_a_re_clean_passes_with_verified_photos_but_never_with_mock_references(env: Env) -> None:
    _re_clean_follow_up(env, "job-rc-ok", photos=True)
    assert review(env, "job-rc-ok").status_code == 200

    _re_clean_follow_up(env, "job-rc-mock", photos=False)
    refused = review(env, "job-rc-mock")
    assert refused.status_code == 409 and refused.json()["error"]["details"]["reason"] == "evidence_not_verifiable"
    with env.database.session_factory() as session:
        assert session.scalar(select(QualityReview.status).where(QualityReview.job_id == "job-rc-mock")) == "pending"
