"""Stage 4 (owner decision 20 Nov 2026, hosting OD-P3-1/2): the Google Cloud Storage adapter of the evidence storage
port. GCS is the production target; the Azure Blob adapter stays in the code but is not selected (production refuses it).

Access model (no key files anywhere):

- The backend uses Application Default Credentials: the Cloud Run service account through the metadata server. A
  service-account KEY FILE (`GOOGLE_APPLICATION_CREDENTIALS`) is refused by the factory, like Azure account keys.
- Client links are V4 signed URLs signed through the IAM `signBlob` API as EVIDENCE_GCS_SIGNER_EMAIL (the runtime service
  account; it needs `roles/iam.serviceAccountTokenCreator` on itself). One object, HTTPS, short expiry:
  - upload: PUT bound to its content type, CREATE-ONLY (`x-goog-if-generation-match: 0`: an existing object is never
    overwritten) and size-bounded (`x-goog-content-length-range: 0,<max>`); the client must send these headers;
  - read: GET, inline, as the stored content type; objects are written with `private, no-store` cache control.
- The bucket is private (uniform bucket-level access, public access prevention); nothing is ever made public.
- `delete` refuses anything outside the raw holding area (`incoming/`): verified evidence cannot be deleted here.
- No network call at start-up: the client, the credentials and the bucket handle are created on first use.

Errors never carry URLs, signatures or provider messages into logs or responses: every SDK, auth or transport failure
becomes `EvidenceStorageUnavailable(<operation>)`.

Not verified against a real GCS bucket (no production access): the SDK calls are exercised with fakes and the V4 signing
offline with a throwaway key (`tests/test_evidence_gcs.py`)."""

import json
import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.evidence.storage import INCOMING_PREFIX, EvidenceStorageUnavailable, ObjectInfo, SignedRequest

READ_CACHE_CONTROL = "private, no-store, max-age=0"
# Present in the environment = a long-lived service-account key could be picked up by Application Default Credentials.
FORBIDDEN_CREDENTIAL_ENV = ("GOOGLE_APPLICATION_CREDENTIALS",)
# Owner, 2026-12-28: Firebase Storage from a host with no Google runtime identity (Railway). The key lives only in this
# environment variable of a NON-production service; `refuse_key_in_production` keeps production on the runtime identity.
KEY_JSON_ENV = "GCS_SERVICE_ACCOUNT_JSON"
GCS_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]")
SERVICE_ACCOUNT_EMAIL = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com")
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
# Callable signature of a URL signer: (key, method=, expires_at=, content_type=, headers=, response_disposition=,
# response_type=) -> url.
Signer = Callable[..., str]


class ForbiddenStorageCredential(RuntimeError):
    """A service-account key file is configured; only the runtime identity (ADC) is allowed."""


def _errors() -> tuple[type[BaseException], ...]:
    """SDK, auth and transport failures (requests' errors are OSError subclasses)."""
    from google.api_core.exceptions import GoogleAPIError
    from google.auth.exceptions import GoogleAuthError

    return (GoogleAPIError, GoogleAuthError, OSError)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def valid_bucket_name(value: str) -> bool:
    return bool(GCS_BUCKET_NAME.fullmatch(value)) and ".." not in value and not value.startswith("goog")


def refuse_key_file_credentials(environ: dict[str, str] | None = None) -> None:
    environ = dict(os.environ) if environ is None else environ
    present = sorted(name for name in FORBIDDEN_CREDENTIAL_ENV if environ.get(name))
    if present:
        raise ForbiddenStorageCredential(
            f"Service-account key files are not allowed for GCS storage ({', '.join(present)} set); use the runtime "
            f"service account (Application Default Credentials).")


def refuse_key_in_production(app_env: str, environ: dict[str, str] | None = None) -> None:
    environ = dict(os.environ) if environ is None else environ
    if app_env == "production" and environ.get(KEY_JSON_ENV):
        raise ForbiddenStorageCredential(f"{KEY_JSON_ENV} may not be set when APP_ENV=production.")


def _key_credentials(raw: str) -> Any:
    from google.oauth2 import service_account

    try:
        return service_account.Credentials.from_service_account_info(json.loads(raw), scopes=[CLOUD_PLATFORM_SCOPE])
    except (ValueError, KeyError, TypeError):
        # Never echo the value: it is a private key.
        raise ForbiddenStorageCredential(f"{KEY_JSON_ENV} is not a valid service account key.") from None


class LazyGcs:
    """The client, credentials and one bucket handle, created on first use (no network call at start-up)."""

    def __init__(self, bucket: str) -> None:
        self._bucket_name = bucket
        self._lock = threading.Lock()
        self._credentials: Any = None
        self._bucket: Any = None

    def credentials(self) -> Any:
        import google.auth
        from google.auth.transport.requests import Request

        with self._lock:
            if self._credentials is None:
                raw = os.environ.get(KEY_JSON_ENV)
                if raw:
                    self._credentials = _key_credentials(raw)
                else:
                    self._credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            return self._credentials

    def bucket(self) -> Any:
        from google.cloud import storage

        credentials = self.credentials()
        with self._lock:
            if self._bucket is None:
                # `project` is only used to list/create buckets, which this adapter never does.
                client = storage.Client(project="ecohomely-unused", credentials=credentials)
                self._bucket = client.bucket(self._bucket_name)
            return self._bucket


class IamUrlSigner:
    """V4 signed URLs through IAM signBlob as `signer_email` (no private key in the process)."""

    def __init__(self, gcs: LazyGcs, signer_email: str) -> None:
        self._gcs = gcs
        self._email = signer_email

    def __call__(self, key: str, **kwargs: Any) -> str:
        credentials = self._gcs.credentials()
        if os.environ.get(KEY_JSON_ENV):  # the key signs by itself; no IAM signBlob call
            return sign_v4(self._gcs.bucket().blob(key), credentials=credentials, **kwargs)
        return sign_v4(self._gcs.bucket().blob(key), service_account_email=self._email,
                       access_token=credentials.token, **kwargs)


def sign_v4(blob: Any, *, method: str, expires_at: datetime, content_type: str | None = None,
            headers: dict[str, str] | None = None, response_disposition: str | None = None,
            response_type: str | None = None, **signing: Any) -> str:
    """One call into the library's V4 signer; `signing` = credentials or service_account_email + access_token."""
    return blob.generate_signed_url(version="v4", expiration=_utc(expires_at), method=method,
                                    content_type=content_type, headers=headers or None,
                                    response_disposition=response_disposition, response_type=response_type,
                                    **signing)


class GcsEvidenceStorage:
    name = "gcs"
    is_real = True

    def __init__(self, bucket: Callable[[], Any], signer: Signer) -> None:
        """`bucket`: returns a `google.cloud.storage.Bucket` (or a test fake with the same methods)."""
        self._bucket = bucket
        self._sign = signer

    def signed_upload(self, key: str, *, content_type: str, max_bytes: int, expires_at: datetime) -> SignedRequest:
        if not key.startswith(INCOMING_PREFIX):
            raise ValueError("Upload links are issued only for the raw holding area.")
        headers = {"x-goog-if-generation-match": "0", "x-goog-content-length-range": f"0,{max_bytes}"}
        try:
            url = self._sign(key, method="PUT", expires_at=expires_at, content_type=content_type, headers=headers)
        except _errors():
            raise EvidenceStorageUnavailable("signed_upload") from None
        return SignedRequest(method="PUT", url=url, headers={"Content-Type": content_type, **headers},
                             expires_at=_utc(expires_at))

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        from google.api_core.exceptions import NotFound

        try:
            blob = self._bucket().get_blob(key)
            if blob is None:
                return None
            size = int(blob.size or 0)
            if size == 0:
                return b""
            return blob.download_as_bytes(start=0, end=min(size, max_bytes) - 1)
        except NotFound:
            return None
        except _errors():
            raise EvidenceStorageUnavailable("read") from None

    def write(self, key: str, data: bytes, *, content_type: str) -> None:
        """Overwrites: only the holder of the upload's row lock writes its evidence key, while the upload is pending."""
        try:
            blob = self._bucket().blob(key)
            blob.cache_control = READ_CACHE_CONTROL
            blob.upload_from_string(data, content_type=content_type, checksum="crc32c")
        except _errors():
            raise EvidenceStorageUnavailable("write") from None

    def head(self, key: str) -> ObjectInfo | None:
        from google.api_core.exceptions import NotFound

        try:
            blob = self._bucket().get_blob(key)
        except NotFound:
            return None
        except _errors():
            raise EvidenceStorageUnavailable("head") from None
        return None if blob is None else ObjectInfo(size_bytes=int(blob.size or 0), content_type=blob.content_type)

    def signed_read(self, key: str, *, expires_at: datetime, filename: str, content_type: str) -> str:
        safe_name = "".join(c for c in filename if c.isalnum() or c in "-_.") or "evidence.jpg"
        try:
            return self._sign(key, method="GET", expires_at=expires_at,
                              response_disposition=f'inline; filename="{safe_name}"', response_type=content_type)
        except _errors():
            raise EvidenceStorageUnavailable("signed_read") from None

    def delete(self, key: str) -> None:
        from google.api_core.exceptions import NotFound

        if not key.startswith(INCOMING_PREFIX):
            raise ValueError("Only raw holding-area objects may be deleted (no evidence deletion in this phase).")
        try:
            self._bucket().blob(key).delete()
        except NotFound:
            return
        except _errors():
            raise EvidenceStorageUnavailable("delete") from None


def build_gcs_evidence_storage(settings: Any, *, environ: dict[str, str] | None = None) -> GcsEvidenceStorage:
    """From settings. Makes no network call: credentials and the bucket are created on the first storage operation."""
    refuse_key_file_credentials(environ)
    refuse_key_in_production(settings.app_env, environ)
    bucket = (settings.evidence_gcs_bucket or "").strip()
    signer = (settings.evidence_gcs_signer_email or "").strip()
    if not valid_bucket_name(bucket) or not SERVICE_ACCOUNT_EMAIL.fullmatch(signer):
        raise RuntimeError("EVIDENCE_GCS_BUCKET and EVIDENCE_GCS_SIGNER_EMAIL are required for "
                           "EVIDENCE_STORAGE_PROVIDER=gcs.")
    gcs = LazyGcs(bucket)
    return GcsEvidenceStorage(gcs.bucket, IamUrlSigner(gcs, signer))
