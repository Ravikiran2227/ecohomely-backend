"""S1-T1 (INTEGRATION_ISSUES I-7, handover 10J): the LOCAL DEVELOPMENT evidence store (`app/evidence/local_dev.py`) and
its signed-request route (`/api/v1/dev/evidence-store/{token}`), end to end through the real E-85 routes:

    intent -> signed PUT (to 05 itself) -> complete (server processing) -> submit `upload_id` -> signed read (GET)

Also: Settings refuse it in production / without a folder / with a non-loopback base URL; the token binds key, method,
content type, size and expiry; tampering, wrong method, expiry, Content-Type mismatch and oversize writes nothing;
non-loopback clients and Host headers are refused; key traversal is refused. SQLite only (the storage is file based;
the E-85 database paths are covered on PostgreSQL by test_evidence_lifecycle.py)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.db.models  # noqa: F401  - registers models on Base.metadata
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core.clock import get_now
from app.db.base import Base
from app.db.session import Database
from app.evidence.local_dev import ROUTE, LocalDevEvidenceStorage, TokenRejected
from app.evidence.storage import EvidenceStorageUnavailable
from app.jobs.models import Job
from app.main import create_app
from app.workers.models import Worker
from tests.conftest import bearer, make_settings, production_settings
from tests.disposable_db import assert_disposable
from tests.evidence_fakes import jpeg_bytes

API = "/api/v1"
WORKER_ID = "w-led"
WORKER = bearer(f"dev:{WORKER_ID}:employee")
BASE = "http://127.0.0.1:8000"
T0 = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database(f"sqlite:///{tmp_path / 'led.db'}")
    assert_disposable(db.engine)
    Base.metadata.create_all(db.engine)
    with db.session_factory() as session, session.begin():
        session.add(Worker(id=WORKER_ID, workforce_type="employee", name="Ravi", phone="+919000000771",
                           service_category="Cleaning", active=True))
    yield db
    Base.metadata.drop_all(db.engine)
    db.dispose()


def _settings(tmp_path: Path, **extra: Any) -> Any:
    return make_settings(evidence_storage_provider="local_dev", evidence_local_dir=str(tmp_path / "store"),
                         evidence_local_base_url=BASE, **extra)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(database: Database, tmp_path: Path, clock: Clock) -> Iterator[TestClient]:
    app = create_app(_settings(tmp_path), database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    app.dependency_overrides[get_now] = lambda: clock.now
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 50000), raise_server_exceptions=False) as c:
        yield c


def _path(url: str) -> str:
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}" == BASE
    return parts.path


def add_job(db: Database, job_id: str) -> None:
    with db.session_factory() as session, session.begin():
        session.add(Job(id=job_id, customer_name="C", service_category="Cleaning", package_name="Deep Home Cleaning",
                        address="1 Test Street", area="Indiranagar", latitude=12.97, longitude=77.59,
                        scheduled_at=T0, estimated_duration_minutes=60, priority="normal", status="in_progress",
                        assigned_worker_id=WORKER_ID))


def intent(client: TestClient, job_id: str, type_: str, data: bytes, cid: str) -> dict[str, Any]:
    response = client.post(f"{API}/worker/jobs/{job_id}/evidence/uploads", headers=WORKER,
                           json={"client_upload_id": cid, "type": type_, "content_type": "image/jpeg",
                                 "size_bytes": len(data)})
    assert response.status_code == 201, response.text
    return response.json()


def put(client: TestClient, request: dict[str, Any], data: bytes, **headers: str) -> Any:
    return client.put(_path(request["url"]), content=data, headers={**request["headers"], **headers})


def store_files(tmp_path: Path) -> list[str]:
    root = tmp_path / "store"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# --- The whole verified path on one machine ---------------------------------------------------------------------


def test_intent_put_complete_submit_and_signed_read(client: TestClient, database: Database, tmp_path: Path) -> None:
    add_job(database, "job-1")
    uploads = []
    for type_, color in (("before", (1, 2, 3)), ("after", (200, 210, 220))):
        data = jpeg_bytes(color=color)
        created = intent(client, "job-1", type_, data, f"cid-{type_}")
        request = created["upload_request"]
        assert request["method"] == "PUT" and request["url"].startswith(f"{BASE}{ROUTE}/")
        assert put(client, request, data).status_code == 201
        assert f"incoming/job-1/{created['upload']['id']}" in store_files(tmp_path)
        done = client.post(f"{API}/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete",
                           headers=WORKER)
        assert done.status_code == 200, done.text
        assert done.json()["upload"]["status"] == "verified"
        uploads.append(done.json()["upload"]["id"])
    # The processed JPEGs are stored; the incoming objects are gone.
    assert store_files(tmp_path) == sorted(
        [f"evidence/job-1/{u}.jpg" for u in uploads] + [f"evidence/job-1/{u}.jpg.meta" for u in uploads])

    items = client.get(f"{API}/worker/jobs/job-1/checklist", headers=WORKER).json()["items"]
    assert client.post(f"{API}/worker/jobs/job-1/checklist", headers=WORKER,
                       json={"items": [{"item_id": i["id"], "completed": True} for i in items]}).status_code == 200
    submitted = client.post(f"{API}/worker/jobs/job-1/evidence", headers=WORKER,
                            json={"items": [{"type": "before", "upload_id": uploads[0]},
                                            {"type": "after", "upload_id": uploads[1]}]})
    assert submitted.status_code == 200, submitted.text
    evidence = submitted.json()["evidence"]

    access = client.post(f"{API}/worker/jobs/job-1/evidence/{evidence[0]['id']}/access", headers=WORKER)
    assert access.status_code == 200, access.text
    photo = client.get(_path(access.json()["url"]))
    assert photo.status_code == 200 and photo.content.startswith(b"\xff\xd8\xff")
    assert photo.headers["content-type"] == "image/jpeg"
    assert photo.headers["cache-control"] == "private, no-store"
    assert photo.headers["x-content-type-options"] == "nosniff"
    # A read URL cannot be used to write, and an upload URL cannot be used to read.
    assert client.put(_path(access.json()["url"]), content=b"x",
                      headers={"Content-Type": "image/jpeg"}).json()["error"]["details"]["reason"] == "signature_invalid"


# --- Refusals on the signed route (nothing written) ---------------------------------------------------------------


def _fresh_request(client: TestClient, database: Database, job_id: str = "job-r") -> tuple[dict[str, Any], bytes]:
    add_job(database, job_id)
    data = jpeg_bytes()
    return intent(client, job_id, "before", data, f"cid-{job_id}")["upload_request"], data


def test_a_tampered_token_is_refused(client: TestClient, database: Database, tmp_path: Path) -> None:
    request, data = _fresh_request(client, database)
    path = _path(request["url"])
    body, signature = path.rsplit("/", 1)[1].split(".")
    forged = f"{path.rsplit('/', 1)[0]}/{body}.{signature[:-2]}AA"
    response = client.put(forged, content=data, headers=request["headers"])
    assert response.status_code == 403 and response.json()["error"]["details"]["reason"] == "signature_invalid"
    assert client.put(f"{ROUTE}/not-a-token", content=data, headers=request["headers"]).status_code == 403
    assert store_files(tmp_path) == []


def test_an_expired_upload_url_is_refused(client: TestClient, database: Database, tmp_path: Path,
                                          clock: Clock) -> None:
    request, data = _fresh_request(client, database)
    clock.now = T0 + timedelta(hours=2)
    response = put(client, request, data)
    assert response.status_code == 403 and response.json()["error"]["details"]["reason"] == "signature_invalid"
    assert store_files(tmp_path) == []


def test_the_signed_content_type_is_enforced(client: TestClient, database: Database, tmp_path: Path) -> None:
    request, data = _fresh_request(client, database)
    response = put(client, request, data, **{"Content-Type": "image/png"})
    assert response.status_code == 403 and response.json()["error"]["details"]["reason"] == "content_type_mismatch"
    assert store_files(tmp_path) == []


def test_an_upload_larger_than_signed_is_refused(client: TestClient, database: Database, tmp_path: Path) -> None:
    request, data = _fresh_request(client, database)
    response = put(client, request, data + b"\0" * (11 * 1024 * 1024))
    assert response.status_code == 422 and response.json()["error"]["details"]["reason"] == "too_large"
    assert store_files(tmp_path) == []


def test_only_loopback_clients_and_hosts(database: Database, tmp_path: Path, client: TestClient) -> None:
    request, data = _fresh_request(client, database)
    path = _path(request["url"])
    rebound = client.put(path, content=data, headers={**request["headers"], "Host": "evil.example"})
    assert rebound.status_code == 403 and rebound.json()["error"]["details"]["reason"] == "loopback_only"
    app = client.app
    with TestClient(app, base_url=BASE, client=("10.0.0.5", 50000), raise_server_exceptions=False) as remote:
        far = remote.put(path, content=data, headers=request["headers"])
    assert far.status_code == 403 and far.json()["error"]["details"]["reason"] == "loopback_only"
    assert store_files(tmp_path) == []


def test_the_route_is_absent_without_the_local_store(database: Database, tmp_path: Path) -> None:
    app = create_app(make_settings(), database=database, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 50000)) as c:
        assert c.put(f"{ROUTE}/x.y", content=b"x").status_code in (404, 405)
    assert not any(getattr(r, "path", "").startswith(ROUTE) for r in app.routes)


# --- Settings and app refusals ----------------------------------------------------------------------------------


def test_settings_refuse_production_missing_folder_and_remote_base_url(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="EVIDENCE_LOCAL_DIR is required"):
        make_settings(evidence_storage_provider="local_dev")
    for url in ("https://127.0.0.1:8000", "http://example.com", "http://127.0.0.1:8000/api",
                "http://user:pw@127.0.0.1:8000", "http://10.0.0.1:8000"):
        with pytest.raises(ValidationError, match="EVIDENCE_LOCAL_BASE_URL"):
            make_settings(evidence_storage_provider="local_dev", evidence_local_dir=str(tmp_path),
                          evidence_local_base_url=url)
    with pytest.raises(ValidationError, match="local_dev is not available when APP_ENV=production"):
        production_settings(evidence_storage_provider="local_dev", evidence_local_dir=str(tmp_path))
    for url in ("http://127.0.0.1:8010", "http://localhost:8000/", "http://[::1]:8000"):
        assert make_settings(evidence_storage_provider="local_dev", evidence_local_dir=str(tmp_path),
                             evidence_local_base_url=url).evidence_local_base_url == url


def test_create_app_refuses_a_non_real_store_in_production(database: Database, tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    object.__setattr__(settings, "app_env", "production")  # simulate a bypassed Settings check
    with pytest.raises(RuntimeError):
        create_app(settings, database=database, auth_provider=DevTokenAuthProvider(),
                   actor_provider=DevActorAuthProvider())


# --- The adapter itself ---------------------------------------------------------------------------------------------


def test_adapter_keys_tokens_and_files(tmp_path: Path) -> None:
    store = LocalDevEvidenceStorage(tmp_path / "s", BASE, signing_key=b"k" * 32)
    for bad in ("../x/y", "incoming/../y", "incoming/a", "other/a/b", "incoming/a/b/c", "incoming/a\\..\\b/c",
                "incoming/a:b/c", "incoming//b"):
        with pytest.raises(EvidenceStorageUnavailable):
            store.write(bad, b"x", content_type="image/jpeg")
    store.write("incoming/j/u", b"abc", content_type="image/jpeg")
    info = store.head("incoming/j/u")
    assert info is not None and info.size_bytes == 3 and info.content_type == "image/jpeg"
    assert store.read("incoming/j/u", max_bytes=2) == b"ab"
    store.delete("incoming/j/u")
    store.delete("incoming/j/u")  # idempotent
    assert store.head("incoming/j/u") is None and store.read("incoming/j/u", max_bytes=9) is None

    expires = T0 + timedelta(minutes=5)
    put_url = store.signed_upload("incoming/j/u", content_type="image/jpeg", max_bytes=10, expires_at=expires).url
    token = put_url.rsplit("/", 1)[1]
    assert store.verify_token(token, method="PUT", now=T0)["k"] == "incoming/j/u"
    with pytest.raises(TokenRejected):
        store.verify_token(token, method="GET", now=T0)
    with pytest.raises(TokenRejected):
        store.verify_token(token, method="PUT", now=expires + timedelta(seconds=1))
    other = LocalDevEvidenceStorage(tmp_path / "s", BASE, signing_key=b"z" * 32)
    with pytest.raises(TokenRejected):
        other.verify_token(token, method="PUT", now=T0)  # another process key
    assert LocalDevEvidenceStorage(tmp_path / "s", BASE).is_real is False
