"""T2-M2: `POST /api/v1/dev/staff/totp-session`, the TEST-ONLY TOTP fallback exchange (contract D8; see
`app/staff/totp_fallback.py`). Mounted only with STAFF_AUTH_PROVIDER=firebase and STAFF_TOTP_FALLBACK_ENABLED (which
`Settings` refuse outside the local emulator); answers loopback clients only.

`Authorization: Bearer <emulator ID token: e-mail/password sign-in, eh_role=staff>`, body `{"code": "123456"}`.
200 `{token, token_type, expires_at, staff_id, roles, second_factor}`; 401 bad sign-in or `mfa_required` (wrong or
reused code); 403 not loopback / unknown or inactive staff; 429 `rate_limited` after 5 wrong codes."""

import logging
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, StringConstraints

from app.audit.service import record
from app.auth.entra import StaffAuthUnavailable, StaffCredentialsInvalid
from app.core.clock import Now
from app.auth.firebase_staff import FirebaseStaffVerifier
from app.core.errors import ApiError, ErrorCode
from app.staff.local_login import LOOPBACK_CLIENTS, loopback_host_header
from app.staff.service import resolve_staff
from app.staff.totp_fallback import CodeRejected, Locked
from app.workers.dependencies import DbSession

access_logger = logging.getLogger("app.auth.access")
_bearer = HTTPBearer(auto_error=False)
_CHALLENGE = {"WWW-Authenticate": "Bearer"}
router = APIRouter(prefix="/dev/staff", tags=["dev staff"])


class TotpSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12)]


class TotpSessionResponse(BaseModel):
    token: str
    token_type: str = "Bearer"
    expires_at: datetime
    staff_id: str
    roles: list[str]
    second_factor: str = "totp (test-only fallback, local emulator)"


def _mfa_required() -> ApiError:
    return ApiError(ErrorCode.UNAUTHORIZED, "A valid second factor is required.", details={"reason": "mfa_required"},
                    headers=_CHALLENGE)


@router.post("/totp-session", response_model=TotpSessionResponse)
def totp_session(body: TotpSessionRequest, request: Request, db: DbSession, now: Now,
                 credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> TotpSessionResponse:
    host = request.client.host if request.client else ""
    if host not in LOOPBACK_CLIENTS:
        raise ApiError(ErrorCode.FORBIDDEN, "The test-only TOTP fallback answers loopback clients only.",
                       details={"reason": "loopback_only"})
    if not loopback_host_header(request):  # T2-M3 / F4: DNS rebinding (a foreign name resolving to 127.0.0.1)
        raise ApiError(ErrorCode.FORBIDDEN, "The test-only TOTP fallback answers requests for a loopback host only.",
                       details={"reason": "host_not_allowed"})
    if getattr(request.app.state, "settings", None) is None or request.app.state.settings.app_env == "production":
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")  # defence in depth: never in production (handover 10G)
    configured = getattr(request.app.state, "staff_verifier", None)
    verifier = getattr(configured, "firebase", configured)  # the Firebase part of a Firebase + Entra verifier
    if not isinstance(verifier, FirebaseStaffVerifier) or verifier.totp_fallback is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "The test-only TOTP fallback is not configured.")
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    try:
        identity, _ = verifier.first_factor(credentials.credentials)
    except StaffCredentialsInvalid:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE) from None
    except StaffAuthUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "Staff authentication is temporarily unavailable.") from None
    principal = resolve_staff(db, identity)
    if principal is None or not principal.active:
        raise ApiError(ErrorCode.FORBIDDEN, "This account is not authorized for ECOHOMELY staff access.",
                       details={"reason": "staff_inactive" if principal is not None else "staff_unknown"})
    try:
        token, expires = verifier.totp_fallback.issue(identity, body.code)
    except Locked as exc:
        raise ApiError(ErrorCode.RATE_LIMITED, "Too many wrong codes. Try again later.",
                       details={"reason": "rate_limited"},
                       headers={"Retry-After": str(exc.retry_after_seconds)}) from None
    except CodeRejected:
        access_logger.warning("Staff TOTP (test fallback) refused: staff=%s", principal.staff_id)
        raise _mfa_required() from None
    access_logger.info("staff.signed_in (test-only TOTP fallback): staff=%s", principal.staff_id)
    record(db, kind="staff.signed_in", actor=principal.staff_id, roles=(r.value for r in principal.roles),
           subject=f"staff:{principal.staff_id}", now=now, after={"realm": "firebase", "second_factor": "totp_test"})
    return TotpSessionResponse(token=token, expires_at=expires, staff_id=principal.staff_id,
                               roles=sorted(r.value for r in principal.roles))
