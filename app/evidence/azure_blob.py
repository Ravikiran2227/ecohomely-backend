"""Phase 2.5C: the Azure Blob Storage adapter of the evidence storage port.

Access model (no account keys anywhere):

- The backend authenticates with Microsoft Entra ID — Managed Identity in
  production (`ManagedIdentityCredential`), a developer's `az login`
  (`AzureCliCredential`) only in development/test. Account keys, connection
  strings and SAS tokens are never read from configuration; the factory
  refuses to start if such variables are present.
- Client links are USER-DELEGATION SAS signed with a short-lived delegation
  key obtained by the backend identity (cached, refreshed before expiry):
  one blob (`sr=b`), HTTPS only, minimal permission, short expiry.
  - upload: `c` (create) only — a raw object can be written once and never
    overwritten, read, listed or deleted with the link;
  - read: `r` only, served inline, `private, no-store`, as image/jpeg.
- The container is private; nothing is ever made public.
- `delete` refuses anything outside the raw holding area (`incoming/`):
  verified evidence cannot be deleted through this adapter in this phase.

Errors never carry URLs, SAS tokens or provider messages into logs or
responses: every SDK failure becomes `EvidenceStorageUnavailable(<operation>)`.

Not verified against a real Azure account: the SDK calls are exercised with
fakes, and SAS generation offline (`tests/test_evidence_azure_blob.py`)."""

import logging
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

from app.core.config import Settings
from app.evidence.storage import (
    INCOMING_PREFIX, EvidenceStorageUnavailable, ObjectInfo, SignedRequest,
)

logger = logging.getLogger(__name__)

# Present in the environment = a key-based credential could be picked up.
FORBIDDEN_CREDENTIAL_ENV = ("AZURE_STORAGE_CONNECTION_STRING", "AZURE_STORAGE_KEY", "AZURE_STORAGE_ACCOUNT_KEY",
                            "AZURE_STORAGE_SAS_TOKEN", "AZURE_CLIENT_SECRET", "AZURE_CLIENT_CERTIFICATE_PATH")
DELEGATION_KEY_LIFETIME = timedelta(hours=6)
DELEGATION_KEY_REFRESH_MARGIN = timedelta(hours=1)
CLOCK_SKEW = timedelta(minutes=5)
READ_CACHE_CONTROL = "private, no-store, max-age=0"


class ForbiddenStorageCredential(RuntimeError):
    """A key-based storage credential is configured; only Entra identities are allowed."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class AzureBlobEvidenceStorage:
    name = "azure_blob"
    is_real = True

    def __init__(self, service_client: Any, container: str, *,
                 utcnow: Callable[[], datetime] = _utcnow) -> None:
        """`service_client`: an `azure.storage.blob.BlobServiceClient` built
        with a token credential (or a test fake with the same methods)."""
        from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError

        self._service = service_client
        self._container = service_client.get_container_client(container)
        self._container_name = container
        self._account_name = service_client.account_name
        self._utcnow = utcnow
        self._key: Any = None
        self._key_expiry: datetime | None = None
        self._key_lock = threading.Lock()
        self._AzureError, self._NotFound, self._Exists = AzureError, ResourceNotFoundError, ResourceExistsError

    # --- delegation key ----------------------------------------------------------------------

    def _delegation_key(self, needed_until: datetime) -> Any:
        """A cached user delegation key valid until at least `needed_until`."""
        with self._key_lock:
            now = self._utcnow()
            if (self._key is None or self._key_expiry is None
                    or self._key_expiry - DELEGATION_KEY_REFRESH_MARGIN < max(now, needed_until)):
                expiry = max(now, needed_until) + DELEGATION_KEY_LIFETIME
                try:
                    self._key = self._service.get_user_delegation_key(key_start_time=now - CLOCK_SKEW,
                                                                      key_expiry_time=expiry)
                except self._AzureError:
                    raise EvidenceStorageUnavailable("get_user_delegation_key") from None
                self._key_expiry = expiry
            return self._key

    def _sas(self, key: str, *, expires_at: datetime, **kwargs: Any) -> str:
        from azure.storage.blob import generate_blob_sas

        expires_at = _utc(expires_at)
        return generate_blob_sas(account_name=self._account_name, container_name=self._container_name,
                                 blob_name=key, user_delegation_key=self._delegation_key(expires_at),
                                 expiry=expires_at, protocol="https", **kwargs)

    def _url(self, key: str, sas: str) -> str:
        return f"{self._container.url.rstrip('/')}/{quote(key, safe='/')}?{sas}"

    # --- the port ----------------------------------------------------------------------------

    def signed_upload(self, key: str, *, content_type: str, max_bytes: int, expires_at: datetime) -> SignedRequest:
        """Create-only PUT for one raw object. Azure cannot bind the size or
        the request's content type in a SAS: the server enforces both when
        it processes the upload."""
        from azure.storage.blob import BlobSasPermissions

        if not key.startswith(INCOMING_PREFIX):
            raise ValueError("Upload links are issued only for the raw holding area.")
        sas = self._sas(key, expires_at=expires_at, permission=BlobSasPermissions(create=True))
        return SignedRequest(method="PUT", url=self._url(key, sas),
                             headers={"x-ms-blob-type": "BlockBlob", "Content-Type": content_type},
                             expires_at=_utc(expires_at))

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        blob = self._container.get_blob_client(key)
        try:
            size = blob.get_blob_properties().size
            if size == 0:
                return b""
            return blob.download_blob(offset=0, length=min(size, max_bytes)).readall()
        except self._NotFound:
            return None
        except self._AzureError:
            raise EvidenceStorageUnavailable("read") from None

    def write(self, key: str, data: bytes, *, content_type: str) -> None:
        """Overwrites: only the holder of the upload's row lock writes its
        evidence key, and only while the upload is still pending."""
        from azure.storage.blob import ContentSettings

        try:
            self._container.get_blob_client(key).upload_blob(
                data, overwrite=True, validate_content=True,
                content_settings=ContentSettings(content_type=content_type, cache_control=READ_CACHE_CONTROL))
        except self._AzureError:
            raise EvidenceStorageUnavailable("write") from None

    def head(self, key: str) -> ObjectInfo | None:
        try:
            props = self._container.get_blob_client(key).get_blob_properties()
        except self._NotFound:
            return None
        except self._AzureError:
            raise EvidenceStorageUnavailable("head") from None
        return ObjectInfo(size_bytes=props.size, content_type=props.content_settings.content_type)

    def signed_read(self, key: str, *, expires_at: datetime, filename: str, content_type: str) -> str:
        from azure.storage.blob import BlobSasPermissions

        safe_name = "".join(c for c in filename if c.isalnum() or c in "-_.") or "evidence.jpg"
        sas = self._sas(key, expires_at=expires_at, permission=BlobSasPermissions(read=True),
                        content_type=content_type, content_disposition=f'inline; filename="{safe_name}"',
                        cache_control=READ_CACHE_CONTROL)
        return self._url(key, sas)

    def delete(self, key: str) -> None:
        if not key.startswith(INCOMING_PREFIX):
            raise ValueError("Only raw holding-area objects may be deleted (no evidence deletion in this phase).")
        try:
            self._container.get_blob_client(key).delete_blob(delete_snapshots="include")
        except self._NotFound:
            return
        except self._AzureError:
            raise EvidenceStorageUnavailable("delete") from None


def refuse_key_based_credentials(environ: dict[str, str] | None = None) -> None:
    environ = dict(os.environ) if environ is None else environ
    present = sorted(name for name in FORBIDDEN_CREDENTIAL_ENV if environ.get(name))
    if present:
        raise ForbiddenStorageCredential(
            f"Key-based Azure credentials are not allowed for evidence storage ({', '.join(present)} set); "
            f"use Managed Identity.")


def _credential(settings: Settings) -> Any:
    if settings.evidence_azure_credential == "managed_identity":
        from azure.identity import ManagedIdentityCredential

        client_id = settings.evidence_azure_managed_identity_client_id
        return ManagedIdentityCredential(client_id=client_id) if client_id else ManagedIdentityCredential()
    if settings.app_env == "production":  # Settings refuses this too
        raise ForbiddenStorageCredential("Only Managed Identity may access evidence storage in production.")
    from azure.identity import AzureCliCredential

    return AzureCliCredential()


def build_azure_blob_storage(settings: Settings, *, environ: dict[str, str] | None = None) -> AzureBlobEvidenceStorage:
    """From settings. Makes no network call: the credential and the
    delegation key are used on the first storage operation."""
    from azure.storage.blob import BlobServiceClient

    refuse_key_based_credentials(environ)
    url = (settings.evidence_azure_account_url or "").strip().rstrip("/")
    if not url or urlsplit(url).scheme != "https":
        raise RuntimeError("EVIDENCE_AZURE_ACCOUNT_URL is required for EVIDENCE_STORAGE_PROVIDER=azure_blob.")
    # The SDK's HTTP logging policy is verbose at INFO; keep it quiet.
    logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
    service = BlobServiceClient(account_url=url, credential=_credential(settings))
    return AzureBlobEvidenceStorage(service, settings.evidence_azure_container)
