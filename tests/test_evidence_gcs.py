"""Stage 4 (owner decision 20 Nov 2026, OD-P3-1/2): the Google Cloud Storage adapters (evidence and KYC), without GCS.

- Signed URLs: the library's REAL V4 signer runs offline with a throwaway RSA key (no network): GOOG4-RSA-SHA256, one
  object on storage.googleapis.com over HTTPS, the create-only / size-range / content-type headers are SIGNED headers.
- The adapter on an in-memory fake bucket that enforces what a signed URL binds (method, expiry, create-only, size range,
  content type); SDK, auth and transport failures fail closed as `EvidenceStorageUnavailable(<operation>)` and leak
  nothing; deleting outside the raw holding area is refused.
- Configuration: bucket + IAM signer required; production accepts only gcs (Azure, local and none refused, also by
  config_check); a service-account key file is refused; start-up makes no network call (credentials are lazy).
- The whole upload -> verify -> submit -> signed read flow through the API on the adapter.
- KYC: the GCS store keeps to its prefixes and reads max_bytes + 1; production still refuses any KYC store.

NOT a real GCS integration test: no bucket is contacted."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import NotFound, ServiceUnavailable
from pydantic import ValidationError

from app.core.config_check import _storage_errors
from app.db.session import Database
from app.evidence import gcs as gcs_module
from app.evidence.gcs import (
    ForbiddenStorageCredential, GcsEvidenceStorage, build_gcs_evidence_storage, refuse_key_file_credentials, sign_v4,
)
from app.evidence.storage import EvidenceStorageUnavailable
from app.kyc.gcs import GcsKycStorage, build_gcs_kyc_storage
from app.kyc.storage import KycStorageUnavailable
from tests.conftest import make_settings, production_settings
from tests.evidence_fakes import jpeg_bytes
from tests.test_evidence_lifecycle import (  # noqa: F401 - `database` is a fixture
    API, WORKER, Clock, _app, add_job, audit, database,
)

NOW = datetime(2030, 1, 3, 5, 0, tzinfo=UTC)
BUCKET = "ecohomely-test-evidence"
SIGNER = "ecohomely-api@ecohomely-test.iam.gserviceaccount.com"
GCS_SETTINGS = {"evidence_storage_provider": "gcs", "evidence_gcs_bucket": BUCKET, "evidence_gcs_signer_email": SIGNER}
SECRET_IN_ERROR = "https://storage.googleapis.com/x?X-Goog-Signature=leaked"


class SignedRequestRefused(Exception):
    pass


class FakeBlob:
    def __init__(self, bucket: "FakeBucket", name: str) -> None:
        self._bucket, self.name = bucket, name
        self.cache_control: str | None = None
        stored = bucket.objects.get(name)
        self.size = len(stored["data"]) if stored else None
        self.content_type = stored["content_type"] if stored else None

    def upload_from_string(self, data: bytes, *, content_type: str, checksum: str) -> None:
        self._bucket.call("write")
        assert checksum == "crc32c"
        self._bucket.objects[self.name] = {"data": bytes(data), "content_type": content_type,
                                           "cache_control": self.cache_control}

    def download_as_bytes(self, *, start: int, end: int) -> bytes:
        self._bucket.call("read")
        if self.name not in self._bucket.objects:
            raise NotFound("gone")
        return self._bucket.objects[self.name]["data"][start:end + 1]

    def delete(self) -> None:
        self._bucket.call("delete")
        if self._bucket.objects.pop(self.name, None) is None:
            raise NotFound("missing")


class FakeBucket:
    """In memory; `available = False` makes every call fail like an outage (with a URL in the message)."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.available = True

    def call(self, _operation: str) -> None:
        if not self.available:
            raise ServiceUnavailable(SECRET_IN_ERROR)

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name)

    def get_blob(self, name: str) -> FakeBlob | None:
        self.call("head")
        return FakeBlob(self, name) if name in self.objects else None


class FakeSigner:
    """Stands in for IAM-signed V4 URLs: records each request and encodes what it binds into the URL."""

    def __init__(self, bucket: FakeBucket) -> None:
        self.bucket = bucket
        self.calls: list[dict[str, Any]] = []

    def __call__(self, key: str, **kwargs: Any) -> str:
        self.bucket.call("sign")
        self.calls.append({"key": key, **kwargs})
        return (f"https://storage.googleapis.com/{BUCKET}/{quote(key, safe='/')}?X-Goog-Signature=fake"
                f"&n={len(self.calls) - 1}")

    def _bound(self, url: str, method: str, now: datetime) -> dict[str, Any]:
        call = self.calls[int(parse_qs(urlsplit(url).query)["n"][0])]
        if call["method"] != method or now >= call["expires_at"]:
            raise SignedRequestRefused(method)
        return call

    def client_put(self, url: str, data: bytes, headers: dict[str, str], *, now: datetime) -> None:
        call = self._bound(url, "PUT", now)
        for name, value in {**call["headers"], "Content-Type": call["content_type"]}.items():
            if headers.get(name) != value:  # a signed header that is missing or changed: the request is refused
                raise SignedRequestRefused(name)
        low, high = (int(x) for x in call["headers"]["x-goog-content-length-range"].split(","))
        if not low <= len(data) <= high or call["key"] in self.bucket.objects:  # size range; if-generation-match: 0
            raise SignedRequestRefused("precondition")
        self.bucket.objects[call["key"]] = {"data": data, "content_type": headers["Content-Type"], "cache_control": None}

    def client_get(self, url: str, *, now: datetime) -> bytes:
        call = self._bound(url, "GET", now)
        return bytes(self.bucket.objects[call["key"]]["data"])


@pytest.fixture
def fake() -> tuple[GcsEvidenceStorage, FakeBucket, FakeSigner]:
    bucket = FakeBucket()
    signer = FakeSigner(bucket)
    return GcsEvidenceStorage(lambda: bucket, signer), bucket, signer


# --- signed URLs ------------------------------------------------------------------------------------------------


def _throwaway_credentials() -> Any:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from google.oauth2 import service_account

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return service_account.Credentials.from_service_account_info({
        "type": "service_account", "client_email": SIGNER, "private_key": pem, "private_key_id": "test",
        "token_uri": "https://oauth2.googleapis.com/token", "project_id": "ecohomely-test"})


def test_the_real_v4_signer_binds_one_object_https_and_the_upload_headers() -> None:
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage

    blob = storage.Client(project="ecohomely-unused", credentials=AnonymousCredentials()).bucket(BUCKET).blob(
        "incoming/job-1/up-1")
    headers = {"x-goog-if-generation-match": "0", "x-goog-content-length-range": "0,1024"}
    url = sign_v4(blob, method="PUT", expires_at=datetime.now(UTC) + timedelta(minutes=10), content_type="image/jpeg",
                  headers=headers, credentials=_throwaway_credentials())
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert parts.scheme == "https" and parts.netloc == "storage.googleapis.com"
    assert unquote(parts.path) == f"/{BUCKET}/incoming/job-1/up-1"
    assert query["X-Goog-Algorithm"] == "GOOG4-RSA-SHA256" and 540 <= int(query["X-Goog-Expires"]) <= 600
    assert set(query["X-Goog-SignedHeaders"].split(";")) == {"content-type", "host", "x-goog-content-length-range",
                                                            "x-goog-if-generation-match"}
    assert query["X-Goog-Credential"].startswith(f"{SIGNER}/") and len(query["X-Goog-Signature"]) == 512
    read = sign_v4(blob, method="GET", expires_at=datetime.now(UTC) + timedelta(minutes=5),
                   response_disposition='inline; filename="a.jpg"', response_type="image/jpeg",
                   credentials=_throwaway_credentials())
    read_query = {k: v[0] for k, v in parse_qs(urlsplit(read).query).items()}
    assert read_query["response-content-type"] == "image/jpeg" and read_query["X-Goog-SignedHeaders"] == "host"


def test_upload_links_are_create_only_size_bounded_and_typed(fake: Any) -> None:
    storage, _, signer = fake
    request = storage.signed_upload("incoming/job-1/up-1", content_type="image/jpeg", max_bytes=1000,
                                    expires_at=NOW + timedelta(minutes=10))
    assert request.method == "PUT" and request.expires_at == NOW + timedelta(minutes=10)
    assert request.headers == {"Content-Type": "image/jpeg", "x-goog-if-generation-match": "0",
                               "x-goog-content-length-range": "0,1000"}
    assert signer.calls[-1]["method"] == "PUT" and signer.calls[-1]["content_type"] == "image/jpeg"
    assert "X-Goog-Signature" not in repr(request)  # the URL is a secret: never in a repr
    with pytest.raises(ValueError, match="raw holding area"):
        storage.signed_upload("evidence/job-1/up-1.jpg", content_type="image/jpeg", max_bytes=10, expires_at=NOW)


def test_read_links_are_get_inline_and_typed(fake: Any) -> None:
    storage, _, signer = fake
    storage.signed_read("evidence/job-1/up-1.jpg", expires_at=NOW, filename='x"; evil.jpg', content_type="image/jpeg")
    call = signer.calls[-1]
    assert call["method"] == "GET" and call["response_type"] == "image/jpeg"
    assert call["response_disposition"] == 'inline; filename="xevil.jpg"'


def test_read_write_head_and_missing_objects(fake: Any) -> None:
    storage, bucket, _ = fake
    assert storage.read("evidence/x.jpg", max_bytes=10) is None and storage.head("evidence/x.jpg") is None
    storage.write("evidence/x.jpg", b"0123456789abc", content_type="image/jpeg")
    assert bucket.objects["evidence/x.jpg"]["cache_control"] == "private, no-store, max-age=0"
    assert storage.read("evidence/x.jpg", max_bytes=4) == b"0123"
    assert storage.read("evidence/x.jpg", max_bytes=100) == b"0123456789abc"
    info = storage.head("evidence/x.jpg")
    assert info is not None and info.size_bytes == 13 and info.content_type == "image/jpeg"


def test_deletion_is_limited_to_the_raw_holding_area_and_idempotent(fake: Any) -> None:
    storage, bucket, _ = fake
    bucket.objects["incoming/job-1/u"] = {"data": b"x", "content_type": "image/jpeg", "cache_control": None}
    storage.delete("incoming/job-1/u")
    storage.delete("incoming/job-1/u")  # missing: not an error
    assert bucket.objects == {}
    with pytest.raises(ValueError, match="raw holding-area"):
        storage.delete("evidence/job-1/u.jpg")


@pytest.mark.parametrize("operation", ["read", "write", "head", "delete", "signed_upload", "signed_read"])
def test_sdk_failures_fail_closed_without_leaking(fake: Any, operation: str) -> None:
    storage, bucket, _ = fake
    bucket.objects["incoming/j/u"] = {"data": b"x", "content_type": "image/jpeg", "cache_control": None}
    bucket.available = False
    calls = {"read": lambda: storage.read("incoming/j/u", max_bytes=5),
             "write": lambda: storage.write("evidence/j/u.jpg", b"x", content_type="image/jpeg"),
             "head": lambda: storage.head("incoming/j/u"), "delete": lambda: storage.delete("incoming/j/u"),
             "signed_upload": lambda: storage.signed_upload("incoming/j/u", content_type="image/jpeg", max_bytes=5,
                                                            expires_at=NOW),
             "signed_read": lambda: storage.signed_read("evidence/j/u.jpg", expires_at=NOW, filename="a.jpg",
                                                        content_type="image/jpeg")}
    with pytest.raises(EvidenceStorageUnavailable) as caught:
        calls[operation]()
    assert str(caught.value) == operation and SECRET_IN_ERROR not in repr(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


# --- configuration ----------------------------------------------------------------------------------------------


def test_settings_require_the_bucket_and_the_iam_signer() -> None:
    assert make_settings(**GCS_SETTINGS).evidence_storage_provider == "gcs"
    for bad in ({"evidence_gcs_bucket": None}, {"evidence_gcs_bucket": "Upper_Case"},
                {"evidence_gcs_bucket": "goog-evidence"}, {"evidence_gcs_signer_email": None},
                {"evidence_gcs_signer_email": "someone@example.com"}):
        with pytest.raises(ValidationError):
            make_settings(**{**GCS_SETTINGS, **bad})


def test_production_accepts_only_gcs_evidence_storage() -> None:
    assert production_settings().evidence_storage_provider == "gcs"  # the shared production fixture
    for provider, extra in (("azure_blob", {"evidence_azure_account_url": "https://a.blob.core.windows.net"}),
                            ("local_dev", {"evidence_local_dir": "x"}), ("none", {})):
        with pytest.raises(ValidationError):
            production_settings(evidence_storage_provider=provider, **extra)
    errors = _storage_errors(make_settings(evidence_storage_provider="azure_blob",
                                           evidence_azure_account_url="https://a.blob.core.windows.net"), True,
                             environ={})
    assert errors == ["EVIDENCE_STORAGE_PROVIDER=azure_blob is refused when APP_ENV=production: only gcs "
                      "(Google Cloud Storage) is allowed"]
    assert _storage_errors(production_settings(), True, environ={}) == []


def test_key_files_are_refused_by_the_factory_and_config_check() -> None:
    with pytest.raises(ForbiddenStorageCredential, match="GOOGLE_APPLICATION_CREDENTIALS"):
        refuse_key_file_credentials({"GOOGLE_APPLICATION_CREDENTIALS": "C:/keys/sa.json"})
    with pytest.raises(ForbiddenStorageCredential):
        build_gcs_evidence_storage(make_settings(**GCS_SETTINGS), environ={"GOOGLE_APPLICATION_CREDENTIALS": "k"})
    errors = _storage_errors(make_settings(**GCS_SETTINGS), False, environ={"GOOGLE_APPLICATION_CREDENTIALS": "k"})
    assert len(errors) == 1 and "never a service-account key file" in errors[0] and "k" not in errors[0].split(":")[0]


def test_production_builds_the_gcs_adapter_without_a_network_call(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import google.auth

    from app.evidence.verifier import PersistedEvidenceVerifier
    from app.main import create_app
    from tests.conftest import FakeCustomerIdentityProvider
    from tests.production_auth import FakeWorkerIdentityProvider, verifier

    def no_network(*_: Any, **__: Any) -> Any:
        raise AssertionError("credentials were requested at start-up")

    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(google.auth, "default", no_network)
    db = Database(f"sqlite:///{tmp_path / 'prod.db'}")
    app = create_app(production_settings(), database=db, customer_identity_provider=FakeCustomerIdentityProvider({}),
                     worker_identity_provider=FakeWorkerIdentityProvider({}), staff_verifier=verifier())
    storage = app.state.evidence_storage
    assert isinstance(storage, GcsEvidenceStorage) and storage.is_real and storage.name == "gcs"
    assert isinstance(app.state.evidence_verifier, PersistedEvidenceVerifier)
    with pytest.raises(AssertionError, match="at start-up"):  # the first storage call is what asks for credentials
        storage.head("incoming/j/u")
    db.dispose()


def test_lazy_credentials_are_fetched_once_and_refreshed(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.auth

    class Creds:
        valid, token, refreshed = False, "t", 0

        def refresh(self, _request: Any) -> None:
            self.refreshed += 1
            self.valid = True

    creds, calls = Creds(), []
    monkeypatch.setattr(google.auth, "default", lambda scopes: calls.append(scopes) or (creds, "p"))
    lazy = gcs_module.LazyGcs(BUCKET)
    assert lazy.credentials() is creds and lazy.credentials() is creds
    assert calls == [[gcs_module.CLOUD_PLATFORM_SCOPE]] and creds.refreshed == 1


# --- end to end through the API, on the adapter -----------------------------------------------------------------


@pytest.fixture
def gcs_env(database: Database) -> Iterator[tuple[TestClient, FakeBucket, FakeSigner, Clock, Database]]:
    clock = Clock()
    bucket = FakeBucket()
    signer = FakeSigner(bucket)
    with TestClient(_app(database, GcsEvidenceStorage(lambda: bucket, signer), clock),  # type: ignore[arg-type]
                    raise_server_exceptions=False) as client:
        yield client, bucket, signer, clock, database


def test_the_full_flow_runs_on_the_gcs_adapter(gcs_env: Any, caplog: pytest.LogCaptureFixture) -> None:
    client, bucket, signer, clock, database = gcs_env
    caplog.set_level(logging.DEBUG)
    add_job(database, "job-1")
    ids = {}
    for type_, color in (("before", (5, 6, 7)), ("after", (250, 240, 230))):
        data = jpeg_bytes(color=color)
        created = client.post(f"{API}/worker/jobs/job-1/evidence/uploads", headers=WORKER,
                              json={"client_upload_id": f"cid-gcs-{type_}", "type": type_,
                                    "content_type": "image/jpeg", "size_bytes": len(data)})
        assert created.status_code == 201, created.text
        upload = created.json()["upload_request"]
        signer.client_put(upload["url"], data, upload["headers"], now=clock.now)
        with pytest.raises(SignedRequestRefused):  # create-only: the raw object cannot be replaced
            signer.client_put(upload["url"], data, upload["headers"], now=clock.now)
        with pytest.raises(SignedRequestRefused):  # the signed headers must be sent unchanged
            signer.client_put(upload["url"], data, {**upload["headers"], "Content-Type": "image/png"}, now=clock.now)
        upload_id = created.json()["upload"]["id"]
        done = client.post(f"{API}/worker/jobs/job-1/evidence/uploads/{upload_id}/complete", headers=WORKER)
        assert done.status_code == 200 and done.json()["upload"]["status"] == "verified", done.text
        ids[type_] = upload_id
    assert set(bucket.objects) == {f"evidence/job-1/{ids['before']}.jpg", f"evidence/job-1/{ids['after']}.jpg"}

    items = client.get(f"{API}/worker/jobs/job-1/checklist", headers=WORKER).json()["items"]
    assert client.post(f"{API}/worker/jobs/job-1/checklist", headers=WORKER,
                       json={"items": [{"item_id": i["id"], "completed": True} for i in items]}).status_code == 200
    submitted = client.post(f"{API}/worker/jobs/job-1/evidence", headers=WORKER,
                            json={"items": [{"type": "before", "upload_id": ids["before"]},
                                            {"type": "after", "upload_id": ids["after"]}]})
    assert submitted.status_code == 200, submitted.text
    evidence_id = submitted.json()["evidence"][0]["id"]
    access = client.post(f"{API}/worker/jobs/job-1/evidence/{evidence_id}/access", headers=WORKER)
    assert access.status_code == 200
    assert signer.client_get(access.json()["url"], now=clock.now).startswith(b"\xff\xd8\xff")
    with pytest.raises(SignedRequestRefused):
        signer.client_get(access.json()["url"], now=clock.now + timedelta(minutes=6))  # expired
    with pytest.raises(SignedRequestRefused):
        signer.client_put(access.json()["url"], b"x", {}, now=clock.now)  # a read link cannot write
    assert "X-Goog-Signature" not in caplog.text  # no signed URL in any log
    actions = [a for a, _, _ in audit(database, "job-1")]
    assert actions.count("incoming_deleted") == 2 and actions[-1] == "signed_read_issued"


def test_a_gcs_outage_never_verifies_and_keeps_the_raw_object(gcs_env: Any) -> None:
    client, bucket, signer, clock, database = gcs_env
    add_job(database, "job-1")
    data = jpeg_bytes()
    created = client.post(f"{API}/worker/jobs/job-1/evidence/uploads", headers=WORKER,
                          json={"client_upload_id": "cid-gcs-down", "type": "before", "content_type": "image/jpeg",
                                "size_bytes": len(data)}).json()
    signer.client_put(created["upload_request"]["url"], data, created["upload_request"]["headers"], now=clock.now)
    bucket.available = False
    path = f"{API}/worker/jobs/job-1/evidence/uploads/{created['upload']['id']}/complete"
    failed = client.post(path, headers=WORKER)
    assert failed.status_code == 503 and failed.json()["error"]["details"] == {"reason": "evidence_storage_unavailable"}
    assert SECRET_IN_ERROR not in failed.text
    assert f"incoming/job-1/{created['upload']['id']}" in bucket.objects
    bucket.available = True
    assert client.post(path, headers=WORKER).json()["upload"]["status"] == "verified"


# --- KYC ----------------------------------------------------------------------------------------------------------


def test_the_kyc_store_keeps_to_its_prefixes_and_reads_max_plus_one() -> None:
    bucket = FakeBucket()
    store = GcsKycStorage(lambda: bucket)
    assert store.is_real and store.name == "gcs" and not store.exists("kyc/a/u")
    store.write("kyc-incoming/a/u", b"0123456789")
    assert bucket.objects["kyc-incoming/a/u"]["content_type"] == "application/octet-stream"
    assert store.read("kyc-incoming/a/u", max_bytes=4) == b"01234"  # max + 1: the caller sees it is too large
    assert store.read("kyc/a/missing", max_bytes=4) is None and store.exists("kyc-incoming/a/u")
    store.delete("kyc-incoming/a/u")
    store.delete("kyc-incoming/a/u")
    for bad in ("evidence/x", "kyc/../evidence/x", "kyc//x", "/kyc/x"):
        with pytest.raises(KycStorageUnavailable):
            store.write(bad, b"x")
    bucket.available = False
    with pytest.raises(KycStorageUnavailable) as caught:
        store.read("kyc/a/u", max_bytes=4)
    assert SECRET_IN_ERROR not in repr(caught.value) and caught.value.__cause__ is None


def test_kyc_gcs_settings_and_production_refusal() -> None:
    ok = make_settings(kyc_storage_provider="gcs", kyc_gcs_bucket="ecohomely-test-kyc", kyc_retention_days=30)
    assert build_gcs_kyc_storage(ok, environ={}).name == "gcs"
    with pytest.raises(ValidationError, match="KYC_GCS_BUCKET"):
        make_settings(kyc_storage_provider="gcs", kyc_retention_days=30)
    with pytest.raises(ValidationError, match="KYC_RETENTION_DAYS"):
        make_settings(kyc_storage_provider="gcs", kyc_gcs_bucket="ecohomely-test-kyc")
    for provider in ("gcs", "local_dev"):  # no real encryptor and no legal retention yet: never in production
        with pytest.raises(ValidationError, match="KYC_STORAGE_PROVIDER must be none"):
            production_settings(kyc_storage_provider=provider, kyc_gcs_bucket="ecohomely-test-kyc",
                                kyc_local_dir="x", kyc_retention_days=30)
    assert _storage_errors(ok, True, environ={})[1:] == []  # gcs KYC itself is not a config_check error


def test_a_key_from_the_environment_is_refused_in_production_and_never_echoed() -> None:
    from app.evidence.gcs import KEY_JSON_ENV, _key_credentials, refuse_key_in_production

    refuse_key_in_production("development", {KEY_JSON_ENV: "{}"})
    with pytest.raises(ForbiddenStorageCredential):
        refuse_key_in_production("production", {KEY_JSON_ENV: "{}"})
    with pytest.raises(ForbiddenStorageCredential) as refused:
        _key_credentials('{"private_key": "not-a-real-key"}')
    assert "not-a-real-key" not in str(refused.value)
