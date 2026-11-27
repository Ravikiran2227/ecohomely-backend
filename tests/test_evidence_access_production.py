"""Phase 2.5C: evidence access control on a PRODUCTION-configured app with
the Azure adapter (fake SDK) — Firebase workers, Entra staff, no dev routes.

- Uploads: only the job's assigned worker; staff and customer tokens can't.
- Signed reads: the assigned worker (own job), Operations (any job), Quality
  Reviewers (jobs with a quality review); never another worker or a
  customer; every issued read is audited with the staff/worker identity.
- No customer evidence route exists; `mock://` evidence is never viewable.
- No signed URL or storage key appears in logs or in error responses."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.core.clock import get_now
from app.db.session import Database
from app.evidence.azure_blob import AzureBlobEvidenceStorage
from app.jobs.completion_models import JobEvidence, QualityReview
from app.jobs.models import Job
from app.workers.models import Worker
from tests.azure_fakes import FakeAzure, FakeBlobServiceClient
from tests.conftest import bearer
from tests.evidence_fakes import jpeg_bytes
from tests.production_auth import (
    OPS_ID, QUALITY_ID, FakeWorkerIdentityProvider, create_production_app, ops, quality, seed_staff,
    worker_identity,
)
from tests.test_evidence_lifecycle import (  # noqa: F401 - `database` is a fixture
    OTHER_WORKER_ID, T0, WORKER_ID, add_job, audit, database,
)

API = "/api/v1"
A, B = bearer("tok-worker-a"), bearer("tok-worker-b")
CUSTOMER = bearer("tok-customer")


@pytest.fixture
def prod(database: Database) -> Iterator[tuple[TestClient, FakeAzure, Database]]:
    seed_staff(database)
    with database.session_factory() as session, session.begin():
        for worker_id, uid in ((WORKER_ID, "uid-a"), (OTHER_WORKER_ID, "uid-b")):
            session.execute(update(Worker).where(Worker.id == worker_id)
                            .values(auth_provider="firebase", auth_subject=uid))
    azure = FakeAzure()
    app = create_production_app(
        database,
        worker_identity_provider=FakeWorkerIdentityProvider({"tok-worker-a": worker_identity("uid-a"),
                                                             "tok-worker-b": worker_identity("uid-b")}),
        evidence_storage=AzureBlobEvidenceStorage(FakeBlobServiceClient(azure), "evidence",
                                                  utcnow=lambda: datetime.now(UTC)))
    app.dependency_overrides[get_now] = lambda: datetime.now(UTC)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, azure, database


def _upload(client: TestClient, azure: FakeAzure, job_id: str, type_: str, color: tuple[int, int, int]) -> str:
    data = jpeg_bytes(color=color)
    created = client.post(f"{API}/worker/jobs/{job_id}/evidence/uploads", headers=A,
                          json={"client_upload_id": f"cid-{job_id}-{type_}", "type": type_,
                                "content_type": "image/jpeg", "size_bytes": len(data)})
    assert created.status_code == 201, created.text
    azure.client_put(created.json()["upload_request"]["url"], data, now=datetime.now(UTC))
    upload_id = created.json()["upload"]["id"]
    done = client.post(f"{API}/worker/jobs/{job_id}/evidence/uploads/{upload_id}/complete", headers=A)
    assert done.json()["upload"]["status"] == "verified", done.text
    return upload_id


def _submitted_job(client: TestClient, azure: FakeAzure, db: Database, job_id: str) -> list[str]:
    add_job(db, job_id)
    before, after = (_upload(client, azure, job_id, "before", (1, 2, 3)),
                     _upload(client, azure, job_id, "after", (200, 201, 202)))
    items = client.get(f"{API}/worker/jobs/{job_id}/checklist", headers=A).json()["items"]
    client.post(f"{API}/worker/jobs/{job_id}/checklist", headers=A,
                json={"items": [{"item_id": i["id"], "completed": True} for i in items]})
    submitted = client.post(f"{API}/worker/jobs/{job_id}/evidence", headers=A,
                            json={"items": [{"type": "before", "upload_id": before},
                                            {"type": "after", "upload_id": after}]})
    assert submitted.status_code == 200, submitted.text
    return [e["id"] for e in submitted.json()["evidence"]]


def _to_review(db: Database, job_id: str) -> None:
    with db.session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.id == job_id).values(status="quality_review"))
        session.add(QualityReview(id=f"qr-{job_id}", job_id=job_id, status="pending"))


def _access(client: TestClient, path: str, headers: dict[str, str]) -> Any:
    return client.post(f"{API}{path}", headers=headers)


def test_only_the_assigned_worker_can_upload(prod: Any) -> None:
    client, _, db = prod
    add_job(db, "job-a")
    body = {"client_upload_id": "cid-acl-1", "type": "before", "content_type": "image/jpeg", "size_bytes": 1000}
    path = f"{API}/worker/jobs/job-a/evidence/uploads"
    assert client.post(path, headers=B, json=body).status_code in (403, 404)  # another worker
    for headers in (ops(), quality(), CUSTOMER, {}):
        assert client.post(path, headers=headers, json=body).status_code == 401
    assert client.post(path, headers=A, json=body).status_code == 201


def test_signed_reads_follow_role_boundaries_and_are_audited(prod: Any, caplog: pytest.LogCaptureFixture) -> None:
    client, azure, db = prod
    caplog.set_level(logging.DEBUG)
    evidence = _submitted_job(client, azure, db, "job-a")
    worker_path = f"/worker/jobs/job-a/evidence/{evidence[0]}/access"
    ops_path = f"/operations/jobs/job-a/evidence/{evidence[0]}/access"
    quality_path = f"/quality/jobs/job-a/evidence/{evidence[0]}/access"

    assert _access(client, worker_path, A).status_code == 200
    assert _access(client, worker_path, B).status_code in (403, 404)       # another worker's job
    assert _access(client, ops_path, ops()).status_code == 200
    assert _access(client, ops_path, quality()).status_code == 403         # reviewer is not Operations
    assert _access(client, quality_path, quality()).status_code == 404     # no review yet: out of scope
    _to_review(db, "job-a")
    assert _access(client, quality_path, quality()).status_code == 200
    assert _access(client, quality_path, ops()).status_code == 403         # Operations is not a reviewer
    for path in (worker_path, ops_path, quality_path):
        assert _access(client, path, CUSTOMER).status_code == 401
        assert _access(client, path, {}).status_code == 401
    for path in (f"/customer/jobs/job-a/evidence/{evidence[0]}/access", f"/dev/quality/jobs/job-a/evidence/x/access",
                 f"/dev/operations/jobs/job-a/evidence/x/access"):
        assert _access(client, path, CUSTOMER).status_code == 404          # no customer or dev route

    reads = [(a, t, i) for a, t, i in audit(db, "job-a") if a == "signed_read_issued"]
    assert reads == [("signed_read_issued", "worker", WORKER_ID), ("signed_read_issued", "operations", OPS_ID),
                     ("signed_read_issued", "quality_reviewer", QUALITY_ID)]
    assert "sig=" not in caplog.text and "incoming/" not in caplog.text


def test_evidence_of_another_job_is_not_reachable_through_a_job_you_may_read(prod: Any) -> None:
    client, azure, db = prod
    evidence_a = _submitted_job(client, azure, db, "job-a")
    add_job(db, "job-b", worker_id=OTHER_WORKER_ID)
    _to_review(db, "job-b")
    for path, headers in ((f"/operations/jobs/job-b/evidence/{evidence_a[0]}/access", ops()),
                          (f"/quality/jobs/job-b/evidence/{evidence_a[0]}/access", quality())):
        response = _access(client, path, headers)
        assert response.status_code == 404 and "evidence/job-a" not in response.text


def test_mock_evidence_is_never_viewable(prod: Any) -> None:
    client, _, db = prod
    add_job(db, "job-m", status="evidence_submitted")
    with db.session_factory() as session, session.begin():
        session.add(JobEvidence(id="evd-mock", job_id="job-m", worker_id=WORKER_ID, evidence_type="after",
                                reference="mock://after-1", captured_at=T0))
    response = _access(client, "/operations/jobs/job-m/evidence/evd-mock/access", ops())
    assert response.status_code == 409 and response.json()["error"]["details"] == {"reason": "evidence_not_viewable"}
    # No link is issued; the refusal itself is audited (Phase 2.6, `test_evidence_access_denials.py`).
    assert [a for a, _, _ in audit(db, "job-m")] == ["signed_read_denied"]


def test_a_reviewer_opens_the_re_clean_history_photos_through_the_earlier_job(prod: Any) -> None:
    """D22: a follow-up's packet lists the earlier job's evidence; the reviewer
    opens it under that earlier job (which has its own review), never through
    the follow-up."""
    client, azure, db = prod
    root_evidence = _submitted_job(client, azure, db, "job-root")
    _to_review(db, "job-root")
    failed = client.post(f"{API}/quality/jobs/job-root/review", headers=quality(),
                         json={"result": "failed", "reason": "Streaks left on the mirror"})
    assert failed.status_code == 200, failed.text
    add_job(db, "job-follow", status="quality_review", re_clean_of="job-root", issue_id=failed.json()["issue"]["id"])
    with db.session_factory() as session, session.begin():
        session.add(QualityReview(id="qr-job-follow", job_id="job-follow", status="pending"))

    packet = client.get(f"{API}/quality/jobs/job-follow", headers=quality())
    assert packet.status_code == 200, packet.text
    [step] = packet.json()["re_clean_history"]
    assert step["job_id"] == "job-root"
    assert sorted(e["id"] for e in step["evidence"]) == sorted(root_evidence)

    for evidence_id in root_evidence:
        assert _access(client, f"/quality/jobs/job-root/evidence/{evidence_id}/access", quality()).status_code == 200
        assert _access(client, f"/quality/jobs/job-follow/evidence/{evidence_id}/access", quality()).status_code == 404
    reads = [(a, t, i) for a, t, i in audit(db, "job-root") if a == "signed_read_issued"]
    assert reads == [("signed_read_issued", "quality_reviewer", QUALITY_ID)] * len(root_evidence)
    assert [a for a, _, _ in audit(db, "job-follow") if a == "signed_read_issued"] == []
