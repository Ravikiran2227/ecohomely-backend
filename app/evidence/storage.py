"""Phase 2.5B: the evidence storage PORT. Provider adapters (Azure Blob in
Phase 2.5C) implement `EvidenceStorage`; nothing here talks to a provider.

There is deliberately no in-process/fake adapter in the application: test
doubles live under `tests/` only, and `create_app` refuses a storage whose
`is_real` is False when APP_ENV=production. With no adapter configured the
upload and read routes answer 503 `evidence_storage_unavailable`.

Object layout (opaque ids only — never names, phones or addresses):

    incoming/{job_id}/{upload_id}        the client's signed upload (unvalidated)
    evidence/{job_id}/{upload_id}.jpg    the server-processed, verified JPEG

Signed URLs are secrets for their lifetime: never log or persist them."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

INCOMING_PREFIX = "incoming/"
EVIDENCE_PREFIX = "evidence/"


class EvidenceStorageUnavailable(Exception):
    """The storage provider could not be reached or answered with an error.
    Callers fail closed: nothing is marked verified, nothing passes."""


@dataclass(frozen=True)
class SignedRequest:
    """A short-lived, single-object, method-bound request the client performs."""

    method: str
    url: str = field(repr=False)
    headers: dict[str, str]
    expires_at: datetime


@dataclass(frozen=True)
class ObjectInfo:
    size_bytes: int
    content_type: str | None


class EvidenceStorage(Protocol):
    # Short provider name for logs and readiness reports ("azure_blob", ...).
    name: str
    # True only for an adapter backed by real private object storage.
    is_real: bool

    def signed_upload(self, key: str, *, content_type: str, max_bytes: int, expires_at: datetime) -> SignedRequest:
        """A signed PUT for exactly `key`, bound to `content_type`. Providers
        that cannot bind `max_bytes` rely on server-side finalisation."""
        ...

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        """At most `max_bytes` of the object, or None if it does not exist."""
        ...

    def write(self, key: str, data: bytes, *, content_type: str) -> None: ...

    def head(self, key: str) -> ObjectInfo | None: ...

    def signed_read(self, key: str, *, expires_at: datetime, filename: str, content_type: str) -> str:
        """A signed GET for exactly `key` (inline, private, no-store)."""
        ...

    def delete(self, key: str) -> None:
        """Idempotent: deleting a missing object is not an error."""
        ...


def incoming_key(job_id: str, upload_id: str) -> str:
    return f"{INCOMING_PREFIX}{job_id}/{upload_id}"


def evidence_key(job_id: str, upload_id: str) -> str:
    return f"{EVIDENCE_PREFIX}{job_id}/{upload_id}.jpg"
