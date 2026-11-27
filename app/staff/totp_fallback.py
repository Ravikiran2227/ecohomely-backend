"""T2-M2: the TEST-ONLY TOTP fallback for staff (contract section 10 "Staff TOTP" and decision D8).

The local Firebase Auth emulator cannot do TOTP. So, only with STAFF_TOTP_FALLBACK_ENABLED (which `Settings` refuse
unless APP_ENV is development/test, STAFF_AUTH_PROVIDER=firebase, the project is a `demo-*` project and
FIREBASE_AUTH_EMULATOR_HOST is a loopback address):

1. the staff member signs in to the emulator with e-mail and password (first factor, `eh_role=staff`);
2. `POST /api/v1/dev/staff/totp-session` with that ID token and a 6-digit code computed from the FIXED, PUBLIC test
   seed of that uid (`test_seed`), from a loopback client only;
3. 05 answers a short session token (`staff-totp-fallback.<payload>.<signature>`, HMAC-SHA256 under a key generated
   when 05 starts, 1 hour); the console sends it as the bearer token; `FirebaseStaffVerifier.verify` accepts it as a
   staff sign-in with the second factor.

A wrong code is 401 `mfa_required`; a code is accepted once per time step (no replay); 5 wrong codes lock that uid for
15 minutes (429 `rate_limited`). The seed is derived from a public label: it protects nothing and exists only so the
console and tests can produce codes; it is never accepted outside the local emulator."""

import base64
import hashlib
import hmac
import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from app.auth.entra import StaffCredentialsInvalid, StaffIdentity
from app.staff import totp

TEST_SEED_LABEL = b"ecohomely-test-only-totp-seed-v1"  # PUBLIC test label; not a secret
PREFIX = "staff-totp-fallback"
LIFETIME = timedelta(hours=1)
MAX_FAILURES = 5
LOCK = timedelta(minutes=15)


def test_seed(uid: str) -> bytes:
    """The fixed per-user TEST seed (20 bytes, like an authenticator secret)."""
    return hmac.new(TEST_SEED_LABEL, uid.encode("utf-8"), hashlib.sha256).digest()[:20]


def test_seed_base32(uid: str) -> str:
    """The same seed as an authenticator app would take it (for the console's test setup)."""
    return base64.b32encode(test_seed(uid)).decode().rstrip("=")


def test_code(uid: str, at: datetime) -> str:
    return totp.totp(test_seed(uid), at.timestamp())


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class CodeRejected(Exception):
    """Wrong, malformed or replayed code -> 401 `mfa_required`."""


class Locked(Exception):
    """Too many wrong codes -> 429 `rate_limited`."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("locked")
        self.retry_after_seconds = retry_after_seconds


class TotpFallback:
    def __init__(self, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 secret: bytes | None = None) -> None:
        self._clock = clock
        self._secret = secret or os.urandom(32)
        self._lock = threading.Lock()
        self._used: dict[str, int] = {}  # uid -> last accepted time step (no replay)
        self._failures: dict[str, list[datetime]] = {}

    @staticmethod
    def is_session_token(token: str) -> bool:
        return token.startswith(PREFIX + ".")

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._secret, payload.encode(), hashlib.sha256).digest())

    def issue(self, identity: StaffIdentity, code: str) -> tuple[str, datetime]:
        now = self._clock()
        uid = identity.object_id
        with self._lock:
            recent = [t for t in self._failures.get(uid, []) if now - t < LOCK]
            self._failures[uid] = recent
            if len(recent) >= MAX_FAILURES:
                raise Locked(max(1, int((recent[0] + LOCK - now).total_seconds())))
            counter = totp.matching_counter(test_seed(uid), code.strip(), now.timestamp())
            if counter is None or counter <= self._used.get(uid, -1):
                recent.append(now)
                raise CodeRejected
            self._used[uid] = counter
            self._failures.pop(uid, None)
        expires = now + LIFETIME
        payload = _b64(json.dumps({"tid": identity.tenant_id, "sub": uid, "exp": int(expires.timestamp()),
                                   "amr": ["pwd", "totp_test_fallback"]}).encode())
        return f"{PREFIX}.{payload}.{self._sign(payload)}", expires

    def verify_session(self, token: str, *, tenant_id: str) -> StaffIdentity:
        try:
            prefix, payload, signature = token.split(".")
            if prefix != PREFIX or not hmac.compare_digest(signature, self._sign(payload)):
                raise StaffCredentialsInvalid
            claims = json.loads(_unb64(payload))
            if int(claims["exp"]) <= int(self._clock().timestamp()) or claims["tid"] != tenant_id:
                raise StaffCredentialsInvalid
            subject = claims["sub"]
            if not isinstance(subject, str) or not subject:
                raise StaffCredentialsInvalid
        except StaffCredentialsInvalid:
            raise
        except Exception:  # noqa: BLE001 - every malformed token is the same refusal; nothing is echoed
            raise StaffCredentialsInvalid from None
        return StaffIdentity(tenant_id=tenant_id, object_id=subject)
