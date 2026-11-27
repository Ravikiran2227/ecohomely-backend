"""T-M2b (contract E-56): the professional's photo for the customer, as a SIGNED, SHORT-LIVED URL (300 s).

The photo is the partner's verified KYC `photo` file (`app.kyc`). The URL carries an HMAC signature over the upload id and the
expiry, so it can be used by an image view without a bearer token, and stops working after `ttl_seconds`. The signing key is
generated per process by `create_app` when a KYC store exists (local development; production has no store, so no photo URL
exists there). Nothing here logs a URL or a key."""

import hashlib
import hmac
from datetime import datetime
from typing import Any

SIGNER: dict[str, Any] = {}  # set by `create_app`: {"key": bytes, "ttl": seconds}
PATH = "/api/v1/customer/professional-photos"


def _signature(key: bytes, upload_id: str, expires: int) -> str:
    return hmac.new(key, f"{upload_id}.{expires}".encode(), hashlib.sha256).hexdigest()


def sign(upload_id: str, now: datetime) -> str | None:
    """The signed relative URL, or None when no signer is configured (no KYC store)."""
    if not SIGNER:
        return None
    expires = int(now.timestamp()) + int(SIGNER["ttl"])
    return f"{PATH}/{upload_id}?exp={expires}&sig={_signature(SIGNER['key'], upload_id, expires)}"


def valid(upload_id: str, expires: int, signature: str, now: datetime) -> bool:
    if not SIGNER or int(now.timestamp()) >= expires:
        return False
    return hmac.compare_digest(_signature(SIGNER["key"], upload_id, expires), signature)
