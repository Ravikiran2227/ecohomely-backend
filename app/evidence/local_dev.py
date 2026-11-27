"""S1-T1 (INTEGRATION_ISSUES I-7, handover 10J): the LOCAL DEVELOPMENT evidence storage adapter. NEW / RECONSTRUCTED.

Follows the KYC local adapter (`app/kyc/storage.py`): files under a throw-away local folder (EVIDENCE_LOCAL_DIR), never
real (`is_real` is False), refused when APP_ENV=production by `Settings` AND by `create_app` (which refuses any evidence
storage that is not real in production). It lets the whole verified-upload path of E-85 run on one machine:

    upload intent -> signed PUT -> server finalisation (processing, verified JPEG) -> submit `upload_id` -> signed read

Signed requests point back at 05 itself, `EVIDENCE_LOCAL_BASE_URL` (loopback only) + `/api/v1/dev/evidence-store/{token}`.
The token is `<payload>.<HMAC-SHA256>` under a key generated when the adapter is created (process memory only, never
stored or logged); the payload binds ONE object key, ONE method (PUT or GET), the content type, the size limit and the
expiry, so a URL cannot be re-pointed, re-used for another method, or used after it expires. Like every signed URL it is
a secret for its lifetime: never log or persist it. The route answers loopback clients only (`dev_store_router`).

Layout as the port defines it (opaque ids only): `incoming/{job_id}/{upload_id}`, `evidence/{job_id}/{upload_id}.jpg`;
each object is a file plus a `.meta` file holding its content type."""

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path

from app.evidence.storage import EvidenceStorageUnavailable, ObjectInfo, SignedRequest

ROUTE = "/api/v1/dev/evidence-store"
KEY_PATTERN_PARTS = ("incoming", "evidence")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class TokenRejected(Exception):
    """A signed-request token that is malformed, forged, expired or used for the wrong method."""


class LocalDevEvidenceStorage:
    name = "local_dev"
    is_real = False

    def __init__(self, root: str | Path, base_url: str, *, signing_key: bytes | None = None) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.base_url = base_url.rstrip("/")
        self._key = signing_key or secrets.token_bytes(32)

    # --- files ---------------------------------------------------------------------------------------------------

    def _path(self, key: str) -> Path:
        parts = key.split("/")
        if (len(parts) != 3 or parts[0] not in KEY_PATTERN_PARTS or any(p in ("", ".", "..") for p in parts)
                or any(c in key for c in "\\:")):
            raise EvidenceStorageUnavailable("invalid object key")
        path = (self.root / Path(*parts)).resolve()
        if self.root not in path.parents:
            raise EvidenceStorageUnavailable("invalid object key")
        return path

    def write(self, key: str, data: bytes, *, content_type: str) -> None:
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            meta = path.with_name(path.name + ".meta")
            meta.write_text(json.dumps({"content_type": content_type}), encoding="utf-8")
        except OSError as exc:
            raise EvidenceStorageUnavailable("local evidence store write failed") from exc

    def read(self, key: str, *, max_bytes: int) -> bytes | None:
        path = self._path(key)
        try:
            with path.open("rb") as handle:
                return handle.read(max_bytes)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise EvidenceStorageUnavailable("local evidence store read failed") from exc

    def head(self, key: str) -> ObjectInfo | None:
        path = self._path(key)
        if not path.is_file():
            return None
        meta = path.with_name(path.name + ".meta")
        content_type = None
        if meta.is_file():
            content_type = json.loads(meta.read_text(encoding="utf-8")).get("content_type")
        return ObjectInfo(size_bytes=path.stat().st_size, content_type=content_type)

    def delete(self, key: str) -> None:
        path = self._path(key)
        for target in (path, path.with_name(path.name + ".meta")):
            try:
                target.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise EvidenceStorageUnavailable("local evidence store delete failed") from exc

    # --- signed requests ----------------------------------------------------------------------------------------------

    def _token(self, payload: dict[str, object]) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        signature = _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{signature}"

    def verify_token(self, token: str, *, method: str, now: datetime) -> dict[str, object]:
        try:
            body, signature = token.split(".")
            expected = _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(signature, expected):
                raise TokenRejected
            payload = json.loads(_unb64(body))
        except (ValueError, json.JSONDecodeError):
            raise TokenRejected from None
        if payload.get("m") != method or not isinstance(payload.get("k"), str):
            raise TokenRejected
        if int(payload.get("exp", 0)) < int(now.timestamp()):
            raise TokenRejected
        self._path(str(payload["k"]))  # a well-formed key of this store
        return payload

    def signed_upload(self, key: str, *, content_type: str, max_bytes: int, expires_at: datetime) -> SignedRequest:
        self._path(key)
        token = self._token({"k": key, "m": "PUT", "ct": content_type, "mb": max_bytes, "exp": int(expires_at.timestamp())})
        return SignedRequest(method="PUT", url=f"{self.base_url}{ROUTE}/{token}",
                             headers={"Content-Type": content_type}, expires_at=expires_at)

    def signed_read(self, key: str, *, expires_at: datetime, filename: str, content_type: str) -> str:
        self._path(key)
        token = self._token({"k": key, "m": "GET", "ct": content_type, "fn": filename, "exp": int(expires_at.timestamp())})
        return f"{self.base_url}{ROUTE}/{token}"


def now_utc() -> datetime:
    return datetime.now(UTC)
