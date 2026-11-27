"""Instant Cycle 3: the worker APPLICANT principal.

An applicant is a verified worker sign-in (the worker Firebase project,
Phone provider) — the UID and phone come from the verified token, never the
request. Unlike `get_current_worker`, no linked `workers` row is needed (a
linked UID is refused: 409 `already_a_worker` at application time).

Development only (dev auth active, no Firebase worker provider): bearer
`dev-applicant:<uid>:<+E.164 phone>` — unsigned, like every dev token."""

import re
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth.worker_identity import WorkerAuthUnavailable, WorkerCredentialsInvalid
from app.core.errors import ApiError, ErrorCode

_bearer = HTTPBearer(auto_error=False)
_CHALLENGE = {"WWW-Authenticate": "Bearer"}
_DEV_TOKEN = re.compile(r"^dev-applicant:(?P<uid>[A-Za-z0-9_-]{1,128}):(?P<phone>\+[1-9][0-9]{7,14})$")
_E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")


@dataclass(frozen=True, repr=False)
class Applicant:
    uid: str
    phone: str

    def __repr__(self) -> str:  # never print a full phone number
        return f"Applicant(uid={self.uid!r}, phone='…{self.phone[-4:]}')"


def get_applicant(request: Request,
                  credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> Applicant:
    return _applicant(request, credentials, check_revoked=False)


def get_revocation_checked_applicant(
        request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> Applicant:
    """R1 identity (O-5): the applicant of a SENSITIVE route (KYC documents,
    incl. the bank document) — a revoked session or disabled / deleted
    Firebase user is 401, a check that cannot run 503 (fail closed)."""
    return _applicant(request, credentials, check_revoked=True)


def _applicant(request: Request, credentials: HTTPAuthorizationCredentials | None, *,
               check_revoked: bool) -> Applicant:
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    provider = getattr(request.app.state, "worker_identity_provider", None)
    if provider is not None:
        try:
            identity = (provider.verify(credentials.credentials, check_revoked=True) if check_revoked
                        else provider.verify(credentials.credentials))
        except WorkerCredentialsInvalid:
            raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE) from None
        except WorkerAuthUnavailable:
            raise ApiError(ErrorCode.UNAVAILABLE, "Sign-in is temporarily unavailable.") from None
        if not identity.phone_number or not _E164.match(identity.phone_number):
            raise ApiError(ErrorCode.FORBIDDEN, "A verified phone number is required to apply.")
        return Applicant(uid=identity.uid, phone=identity.phone_number)
    if getattr(request.app.state, "auth_provider", None) is None:  # dev auth off and no Firebase: nothing to verify with
        raise ApiError(ErrorCode.UNAVAILABLE, "Authentication is not configured.")
    match = _DEV_TOKEN.match(credentials.credentials)
    if match is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE)
    return Applicant(uid=match["uid"], phone=match["phone"])


CurrentApplicant = Annotated[Applicant, Depends(get_applicant)]
SensitiveApplicant = Annotated[Applicant, Depends(get_revocation_checked_applicant)]
