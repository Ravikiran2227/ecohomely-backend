"""Stage 4 (owner decision 20 Nov 2026, hosting OD-P3-1/2): the Google Cloud Storage adapter of the KYC file store port.

Same identity model as the evidence adapter (`app/evidence/gcs.py`): the runtime service account through Application
Default Credentials, never a key file; no network call at start-up. A SEPARATE private bucket (KYC_GCS_BUCKET) so KYC
access can be granted and audited apart from job evidence. Objects are opaque ids under `kyc-incoming/` and `kyc/` only.

This adapter is real storage, but production still refuses a KYC store until a REAL encryptor exists behind the
`KycEncryptor` hook and legal has set the retention (`Settings._kyc_store_fails_closed`): storing documents in a bucket is
not, on its own, the encryption the KYC design requires."""

from collections.abc import Callable
from typing import Any

from app.evidence.gcs import LazyGcs, refuse_key_file_credentials, refuse_key_in_production, valid_bucket_name
from app.kyc.storage import INCOMING_PREFIX, STORED_PREFIX, KycStorageUnavailable


def _errors() -> tuple[type[BaseException], ...]:
    from google.api_core.exceptions import GoogleAPIError
    from google.auth.exceptions import GoogleAuthError

    return (GoogleAPIError, GoogleAuthError, OSError)


class GcsKycStorage:
    name = "gcs"
    is_real = True

    def __init__(self, bucket: Callable[[], Any]) -> None:
        self._bucket = bucket

    @staticmethod
    def _key(key: str) -> str:
        if not key.startswith((INCOMING_PREFIX, STORED_PREFIX)) or ".." in key or "//" in key:
            raise KycStorageUnavailable("invalid object key")
        return key

    def write(self, key: str, data: bytes) -> None:
        try:
            blob = self._bucket().blob(self._key(key))
            blob.cache_control = "private, no-store, max-age=0"
            blob.upload_from_string(data, content_type="application/octet-stream", checksum="crc32c")
        except _errors():
            raise KycStorageUnavailable("write failed") from None

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        """At most `max_bytes + 1` bytes (as the local adapter), so a caller can tell an oversize object."""
        from google.api_core.exceptions import NotFound

        try:
            blob = self._bucket().get_blob(self._key(key))
            if blob is None:
                return None
            if int(blob.size or 0) == 0:
                return b""
            return blob.download_as_bytes(start=0, end=min(int(blob.size), max_bytes + 1) - 1)
        except NotFound:
            return None
        except _errors():
            raise KycStorageUnavailable("read failed") from None

    def delete(self, key: str) -> None:
        from google.api_core.exceptions import NotFound

        try:
            self._bucket().blob(self._key(key)).delete()
        except NotFound:
            return
        except _errors():
            raise KycStorageUnavailable("delete failed") from None

    def exists(self, key: str) -> bool:
        try:
            return self._bucket().get_blob(self._key(key)) is not None
        except _errors():
            raise KycStorageUnavailable("exists failed") from None


def build_gcs_kyc_storage(settings: Any, *, environ: dict[str, str] | None = None) -> GcsKycStorage:
    """From settings; no network call (the bucket handle is created on first use)."""
    refuse_key_file_credentials(environ)
    refuse_key_in_production(settings.app_env, environ)
    bucket = (settings.kyc_gcs_bucket or "").strip()
    if not valid_bucket_name(bucket):
        raise RuntimeError("KYC_GCS_BUCKET is required for KYC_STORAGE_PROVIDER=gcs.")
    return GcsKycStorage(LazyGcs(bucket).bucket)
