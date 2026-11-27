"""T-M1b: the LOCAL staff sign-in (development and test only; never production).

For running the Admin console against a local 05 on loopback before Firebase staff login with TOTP exists (T-M4).
A token is `local-staff.<payload>.<signature>`: a JSON payload (the staff object id, an expiry) signed with HMAC-SHA256
under a key generated when 05 starts, so every restart invalidates all local tokens and nothing is stored. Roles still
come only from the staff grants in the database (`staff_role_grants`), never from the token.

This is a test-only fallback like the fixed-seed TOTP verifier of contract D8: no second factor. It is refused by
`Settings` outside development/test and for a non-loopback API host, and by `config_check` outside the development
deployment; the login route (`app/staff/local_login.py`) also answers only loopback clients."""

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta

from app.auth.entra import StaffCredentialsInvalid, StaffIdentity

LOCAL_TENANT = "local-dev"  # the `entra_tenant_id` of locally seeded staff
PREFIX = "local-staff"
LIFETIME = timedelta(hours=8)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class LocalStaffVerifier:
    """Same `verify(token) -> StaffIdentity` interface as `EntraTokenVerifier`."""

    name = "local"

    def __init__(self, secret: bytes | None = None, *, clock=lambda: datetime.now(UTC)) -> None:  # type: ignore[no-untyped-def]
        self._secret = secret or os.urandom(32)
        self._clock = clock

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._secret, payload.encode(), hashlib.sha256).digest())

    def issue(self, object_id: str) -> tuple[str, datetime]:
        expires = self._clock() + LIFETIME
        payload = _b64(json.dumps({"sub": object_id, "exp": int(expires.timestamp())}).encode())
        return f"{PREFIX}.{payload}.{self._sign(payload)}", expires

    def verify(self, token: str) -> StaffIdentity:
        try:
            prefix, payload, signature = token.split(".")
            if prefix != PREFIX or not hmac.compare_digest(signature, self._sign(payload)):
                raise StaffCredentialsInvalid
            claims = json.loads(_unb64(payload))
            if int(claims["exp"]) <= int(self._clock().timestamp()):
                raise StaffCredentialsInvalid
            subject = claims["sub"]
            if not isinstance(subject, str) or not subject:
                raise StaffCredentialsInvalid
        except StaffCredentialsInvalid:
            raise
        except Exception:  # noqa: BLE001 - every malformed token is the same refusal; nothing is echoed
            raise StaffCredentialsInvalid from None
        return StaffIdentity(tenant_id=LOCAL_TENANT, object_id=subject)
