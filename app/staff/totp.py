"""T2-M2: RFC 6238 TOTP (HMAC-SHA1, 30-second steps, 6 digits), standard library only.

Used ONLY by the test-only fallback (`app/staff/totp_fallback.py`, contract D8): in production the second factor
is checked by Firebase / Identity Platform, and 05 only reads the verified `sign_in_second_factor` claim."""

import hashlib
import hmac
import struct

STEP_SECONDS = 30
DIGITS = 6


def hotp(secret: bytes, counter: int, digits: int = DIGITS) -> str:
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def counter_at(unix_seconds: float, step: int = STEP_SECONDS) -> int:
    return int(unix_seconds // step)


def totp(secret: bytes, unix_seconds: float, digits: int = DIGITS) -> str:
    return hotp(secret, counter_at(unix_seconds), digits)


def matching_counter(secret: bytes, code: str, unix_seconds: float, *, window: int = 1) -> int | None:
    """The time step (within +/- `window` steps, for clock drift) whose code equals `code`, or None.
    Constant-time comparison per candidate."""
    if len(code) != DIGITS or not code.isdigit():
        return None
    now = counter_at(unix_seconds)
    for counter in range(now - window, now + window + 1):
        if hmac.compare_digest(hotp(secret, counter), code):
            return counter
    return None
