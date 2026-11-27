"""Phase 2.5E: LIVE Azure evidence storage integration test (opt-in).

Runs ONLY with a real, NON-PRODUCTION storage account and a dedicated test
container — skipped otherwise, so the normal suite never touches Azure:

    ECOHOMELY_AZURE_IT=1
    ECOHOMELY_AZURE_IT_ACCOUNT_URL=https://<account>.blob.core.windows.net
    ECOHOMELY_AZURE_IT_CONTAINER=evidence-it          # must start with "evidence-it"
    ECOHOMELY_AZURE_IT_CREDENTIAL=azure_cli           # or managed_identity (inside Azure)
    ECOHOMELY_AZURE_IT_POLICY_FILE=policy.json        # optional: `az storage account management-policy show`

The API runs in-process (dev auth, APP_ENV=test) on a throwaway SQLite file;
storage is real: user-delegation SAS, real PUT/GET over HTTPS, the server's
processing and the raw-object lifecycle. Expiry checks wait ~65 s each.
Teardown removes only the objects this run created, in the test container.
See docs/phase2_5e_azure_device_validation.md for the procedure."""

import hashlib
import io
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

ENABLED = os.environ.get("ECOHOMELY_AZURE_IT") == "1"
pytestmark = pytest.mark.skipif(not ENABLED, reason="live Azure test: set ECOHOMELY_AZURE_IT=1 (see module doc)")

ACCOUNT_URL = os.environ.get("ECOHOMELY_AZURE_IT_ACCOUNT_URL", "")
CONTAINER = os.environ.get("ECOHOMELY_AZURE_IT_CONTAINER", "evidence-it")
CREDENTIAL = os.environ.get("ECOHOMELY_AZURE_IT_CREDENTIAL", "azure_cli")
POLICY_FILE = os.environ.get("ECOHOMELY_AZURE_IT_POLICY_FILE")
API = "/api/v1"
WORKER_ID, OTHER_ID = "w-it", "w-it-other"
TTL = 60  # the shortest link lifetime the settings allow


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


WORKER, OTHER = _bearer(f"dev:{WORKER_ID}:employee"), _bearer(f"dev:{OTHER_ID}:employee")


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    if not CONTAINER.startswith("evidence-it"):
        pytest.fail("ECOHOMELY_AZURE_IT_CONTAINER must be a dedicated test container named evidence-it*")
    import httpx
    from fastapi.testclient import TestClient

    import app.db.models  # noqa: F401
    from app.auth.dev_actors import DevActorAuthProvider
    from app.auth.dev_provider import DevTokenAuthProvider
    from app.db.base import Base
    from app.db.session import Database
    from app.evidence.azure_blob import build_azure_blob_storage
    from app.main import create_app
    from app.workers.models import Worker
    from tests.conftest import make_settings

    settings = make_settings(
        evidence_storage_provider="azure_blob", evidence_azure_account_url=ACCOUNT_URL,
        evidence_azure_container=CONTAINER, evidence_azure_credential=CREDENTIAL,
        evidence_upload_url_ttl_seconds=TTL, evidence_read_url_ttl_seconds=TTL)
    database = Database(f"sqlite:///{tmp_path_factory.mktemp('azure-it') / 'it.db'}")
    Base.metadata.create_all(database.engine)
    with database.session_factory() as session, session.begin():
        for worker_id, phone in ((WORKER_ID, "+919000000901"), (OTHER_ID, "+919000000902")):
            session.add(Worker(id=worker_id, workforce_type="employee", name=f"IT {worker_id}", phone=phone,
                               service_category="Cleaning", active=True))
    storage = build_azure_blob_storage(settings)
    app = create_app(settings, database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider(), evidence_storage=storage)
    created_jobs: list[str] = []
    with TestClient(app, raise_server_exceptions=False) as client, httpx.Client(timeout=60) as http:
        yield {"client": client, "http": http, "storage": storage, "database": database, "app": app,
               "settings": settings, "jobs": created_jobs}
    # Teardown: only this run's objects, only in the dedicated test container.
    container = storage._container  # noqa: SLF001 - test cleanup
    for job_id in created_jobs:
        for prefix in (f"incoming/{job_id}/", f"evidence/{job_id}/"):
            for blob in container.list_blobs(name_starts_with=prefix):
                container.get_blob_client(blob.name).delete_blob(delete_snapshots="include")
    database.dispose()


def _job(live: dict[str, Any], status: str = "in_progress", worker_id: str = WORKER_ID) -> str:
    from app.jobs.models import Job

    job_id = f"job-it-{uuid4().hex[:12]}"
    with live["database"].session_factory() as session, session.begin():
        session.add(Job(id=job_id, customer_name="IT", service_category="Cleaning", package_name="Deep Home Cleaning",
                        address="1 Test Street", area="Indiranagar", latitude=12.97, longitude=77.59,
                        scheduled_at=datetime.now(UTC), estimated_duration_minutes=60, priority="normal",
                        status=status, assigned_worker_id=worker_id))
    live["jobs"].append(job_id)
    return job_id


def _photo(color: tuple[int, int, int] = (90, 120, 150), *, gps: bool = True, size: tuple[int, int] = (1280, 960)) -> bytes:
    from tests.evidence_fakes import gps_exif, jpeg_bytes

    return jpeg_bytes(size, color, exif=gps_exif() if gps else None)


def _intent(live: dict[str, Any], job_id: str, data: bytes, cid: str | None = None, type_: str = "before",
            headers: dict[str, str] = WORKER) -> Any:
    return live["client"].post(f"{API}/worker/jobs/{job_id}/evidence/uploads", headers=headers, json={
        "client_upload_id": cid or f"cid-{uuid4().hex[:16]}", "type": type_, "content_type": "image/jpeg",
        "size_bytes": len(data)})


def _put(live: dict[str, Any], request: dict[str, Any], data: bytes) -> int:
    return live["http"].put(request["url"], content=data, headers=request["headers"]).status_code


def _complete(live: dict[str, Any], job_id: str, upload_id: str, headers: dict[str, str] = WORKER) -> Any:
    return live["client"].post(f"{API}/worker/jobs/{job_id}/evidence/uploads/{upload_id}/complete", headers=headers)


def _verified_photo(live: dict[str, Any], job_id: str, data: bytes, type_: str = "before") -> dict[str, Any]:
    created = _intent(live, job_id, data, type_=type_)
    assert created.status_code == 201, created.text
    assert _put(live, created.json()["upload_request"], data) == 201
    done = _complete(live, job_id, created.json()["upload"]["id"])
    assert done.status_code == 200 and done.json()["upload"]["status"] == "verified", done.text
    return done.json()["upload"]


def _submit(live: dict[str, Any], job_id: str, before: str, after: str) -> list[dict[str, Any]]:
    client = live["client"]
    items = client.get(f"{API}/worker/jobs/{job_id}/checklist", headers=WORKER).json()["items"]
    assert client.post(f"{API}/worker/jobs/{job_id}/checklist", headers=WORKER, json={
        "items": [{"item_id": i["id"], "completed": True} for i in items]}).status_code == 200
    submitted = client.post(f"{API}/worker/jobs/{job_id}/evidence", headers=WORKER, json={"items": [
        {"type": "before", "upload_id": before}, {"type": "after", "upload_id": after}]})
    assert submitted.status_code == 200, submitted.text
    return submitted.json()["evidence"]


def _audit(live: dict[str, Any], job_id: str) -> list[str]:
    from sqlalchemy import select

    from app.evidence.models import EvidenceAccessLog

    with live["database"].session_factory() as session:
        return list(session.scalars(select(EvidenceAccessLog.action).where(EvidenceAccessLog.job_id == job_id)
                                    .order_by(EvidenceAccessLog.id)))


# 1 -------------------------------------------------------------------------------------------------------------


def test_01_the_backend_identity_obtains_upload_authorization(live: dict[str, Any]) -> None:
    from urllib.parse import parse_qs, urlsplit

    signed = live["storage"].signed_upload(f"incoming/_it/{uuid4().hex}", content_type="image/jpeg", max_bytes=10,
                                          expires_at=datetime.now(UTC) + timedelta(minutes=2))
    query = parse_qs(urlsplit(signed.url).query)
    assert query["sp"] == ["c"] and query["sr"] == ["b"] and query["spr"] == ["https"]
    assert "skoid" in query  # a user delegation SAS: signed by the backend's Entra identity, not an account key


# 2-6, 12 -------------------------------------------------------------------------------------------------------


def test_02_a_real_jpeg_is_uploaded_processed_stripped_verified_and_the_raw_removed(live: dict[str, Any]) -> None:
    from PIL import Image
    from sqlalchemy import select

    from app.evidence.models import EvidenceUpload

    job_id = _job(live)
    original = _photo()
    assert Image.open(io.BytesIO(original)).getexif().get_ifd(0x8825)  # the original carries GPS
    upload = _verified_photo(live, job_id, original)
    storage = live["storage"]
    assert storage.head(f"incoming/{job_id}/{upload['id']}") is None          # raw removed after finalisation
    info = storage.head(f"evidence/{job_id}/{upload['id']}.jpg")
    assert info is not None and info.content_type == "image/jpeg"

    after = _verified_photo(live, job_id, _photo((200, 180, 160)), type_="after")
    evidence = _submit(live, job_id, upload["id"], after["id"])
    access = live["client"].post(f"{API}/worker/jobs/{job_id}/evidence/{evidence[0]['id']}/access", headers=WORKER)
    assert access.status_code == 200
    downloaded = live["http"].get(access.json()["url"])
    assert downloaded.status_code == 200 and downloaded.headers["content-type"] == "image/jpeg"
    assert "no-store" in downloaded.headers.get("cache-control", "")
    processed = Image.open(io.BytesIO(downloaded.content))
    assert processed.format == "JPEG" and not processed.getexif() and "icc_profile" not in processed.info
    with live["database"].session_factory() as session:
        row = session.scalar(select(EvidenceUpload).where(EvidenceUpload.id == upload["id"]))
    assert row is not None and hashlib.sha256(downloaded.content).hexdigest() == row.sha256
    assert _audit(live, job_id) == ["upload_intent_issued", "upload_verified", "incoming_deleted",
                                    "upload_intent_issued", "upload_verified", "incoming_deleted",
                                    "signed_read_issued"]


# 7 -------------------------------------------------------------------------------------------------------------


def test_07_read_links_work_and_expire(live: dict[str, Any]) -> None:
    job_id = _job(live)
    before = _verified_photo(live, job_id, _photo((11, 22, 33)))
    after = _verified_photo(live, job_id, _photo((44, 55, 66)), type_="after")
    evidence = _submit(live, job_id, before["id"], after["id"])
    url = live["client"].post(f"{API}/worker/jobs/{job_id}/evidence/{evidence[1]['id']}/access",
                              headers=WORKER).json()["url"]
    assert live["http"].get(url).status_code == 200
    time.sleep(TTL + 5)
    assert live["http"].get(url).status_code == 403


# 8 -------------------------------------------------------------------------------------------------------------


def test_08_unauthorized_access_is_rejected(live: dict[str, Any]) -> None:
    job_id = _job(live)
    data = _photo((70, 80, 90))
    created = _intent(live, job_id, data).json()
    link = created["upload_request"]
    assert _intent(live, job_id, data, headers=OTHER).status_code in (403, 404)           # another worker
    assert live["client"].post(f"{API}/worker/jobs/{job_id}/evidence/uploads",
                               json={}).status_code == 401                               # no session
    assert _put(live, link, data) == 201
    assert _put(live, link, b"replacement") == 409                                         # create-only
    assert live["http"].get(link["url"]).status_code == 403                                # upload link can't read
    assert live["http"].get(link["url"].split("?", 1)[0]).status_code != 200              # private container
    assert _complete(live, job_id, created["upload"]["id"], headers=OTHER).status_code in (403, 404)
    assert _complete(live, job_id, created["upload"]["id"]).json()["upload"]["status"] == "verified"


def test_08b_upload_links_expire(live: dict[str, Any]) -> None:
    job_id = _job(live)
    data = _photo((15, 25, 35))
    cid = f"cid-it-expiry-{uuid4().hex[:8]}"
    created = _intent(live, job_id, data, cid=cid).json()
    time.sleep(TTL + 5)
    assert _put(live, created["upload_request"], data) == 403                      # expired link refused
    again = _intent(live, job_id, data, cid=cid).json()                             # the app's recovery: same id
    assert again["upload"]["id"] == created["upload"]["id"]                          # same upload, fresh link
    assert _put(live, again["upload_request"], data) == 201
    assert _complete(live, job_id, created["upload"]["id"]).json()["upload"]["status"] == "verified"


# 9 -------------------------------------------------------------------------------------------------------------


def test_09_mock_references_never_pass_verification(live: dict[str, Any]) -> None:
    from app.core.errors import ApiError
    from app.evidence.verifier import PersistedEvidenceVerifier
    from app.jobs.completion_models import JobEvidence
    from app.reclean.evidence import require_verifiable_evidence

    mock = JobEvidence(id="evd-it-mock", job_id="job-x", worker_id=WORKER_ID, evidence_type="after",
                       reference="mock://after-1", captured_at=datetime.now(UTC))
    with pytest.raises(ApiError) as refused:
        require_verifiable_evidence([mock], PersistedEvidenceVerifier(live["storage"]))
    assert refused.value.details["reason"] == "evidence_not_verifiable"


# 10 ------------------------------------------------------------------------------------------------------------


def test_10_the_accounts_lifecycle_rules_cannot_reach_verified_evidence(live: dict[str, Any]) -> None:
    import json

    from app.evidence.lifecycle import check_azure_lifecycle_policy
    from app.evidence.service import EvidenceLimits

    if not POLICY_FILE:
        pytest.skip("set ECOHOMELY_AZURE_IT_POLICY_FILE to the account's management policy JSON")
    document = json.loads(Path(POLICY_FILE).read_text(encoding="utf-8"))
    production_container = os.environ.get("ECOHOMELY_AZURE_IT_POLICY_CONTAINER", "evidence")
    check_azure_lifecycle_policy(document.get("policy", document), production_container,
                                 EvidenceLimits.from_settings(live["settings"]))


# 11 ------------------------------------------------------------------------------------------------------------


def test_11_a_storage_failure_keeps_the_raw_photo_and_a_retry_succeeds(live: dict[str, Any],
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    from app.evidence.storage import EvidenceStorageUnavailable

    job_id = _job(live)
    data = _photo((120, 60, 30))
    created = _intent(live, job_id, data).json()
    upload_id = created["upload"]["id"]
    assert _put(live, created["upload_request"], data) == 201
    storage = live["storage"]
    real_write = storage.write

    def failing_write(*args: Any, **kwargs: Any) -> None:
        raise EvidenceStorageUnavailable("write")

    monkeypatch.setattr(storage, "write", failing_write)
    failed = _complete(live, job_id, upload_id)
    assert failed.status_code == 503 and failed.json()["error"]["details"]["reason"] == "evidence_storage_unavailable"
    assert storage.head(f"incoming/{job_id}/{upload_id}") is not None                # the only copy is kept
    monkeypatch.setattr(storage, "write", real_write)
    assert _complete(live, job_id, upload_id).json()["upload"]["status"] == "verified"
    assert storage.head(f"incoming/{job_id}/{upload_id}") is None
    assert "completion_failed" in _audit(live, job_id)


def test_11b_rejected_raw_is_quarantined_then_cleaned_and_evidence_kept(live: dict[str, Any]) -> None:
    from app.evidence.lifecycle import cleanup_raw_uploads
    from app.evidence.service import EvidenceLimits

    job_id = _job(live)
    kept = _verified_photo(live, job_id, _photo((1, 99, 1)))
    small = _photo((99, 1, 1), size=(100, 100))
    created = _intent(live, job_id, small).json()
    assert _put(live, created["upload_request"], small) == 201
    assert _complete(live, job_id, created["upload"]["id"]).json()["upload"]["status"] == "rejected"
    raw = f"incoming/{job_id}/{created['upload']['id']}"
    storage = live["storage"]
    assert storage.head(raw) is not None                                              # quarantined
    with live["database"].session_factory() as session:
        report = cleanup_raw_uploads(session, storage, now=datetime.now(UTC) + timedelta(hours=73),
                                     limits=EvidenceLimits.from_settings(live["settings"]))
    assert created["upload"]["id"] in report.deleted and not report.storage_unavailable
    assert storage.head(raw) is None
    assert storage.head(f"evidence/{job_id}/{kept['id']}.jpg") is not None           # evidence untouched


def test_12_the_integrity_check_confirms_stored_evidence(live: dict[str, Any]) -> None:
    from app.evidence.verifier import integrity_check

    with live["database"].session_factory() as session:
        report = integrity_check(session, live["storage"])
    assert report.checked >= 1 and report.mismatched_upload_ids == [] and not report.storage_unavailable
