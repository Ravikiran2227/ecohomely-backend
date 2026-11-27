"""T-M1b: `POST /api/v1/dev/staff/login`, the local staff sign-in (STAFF_AUTH_PROVIDER=local only; the route does not
exist otherwise). Development and test only, loopback clients only, no second factor: see `app/auth/local_staff.py`.

Body `{"staff": "<local staff key>"}` (the keys come from `python -m app.dev.local_seed`). Answers 200 with a bearer
token for `Authorization: Bearer ...`, the staff id and the roles granted in the database. Unknown key: 401 (the same
answer for every problem); inactive member: 403; a client that is not on loopback: 403; a `Host` header that is not
a loopback name: 403 `host_not_allowed` (T2-M3, finding F4: DNS rebinding)."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select

from app.auth.local_staff import LOCAL_TENANT, LocalStaffVerifier
from app.core.errors import ApiError, ErrorCode
from app.staff.models import StaffMember, StaffRoleGrant
from app.workers.dependencies import DbSession

LOOPBACK_CLIENTS = ("127.0.0.1", "::1", "localhost")
LOOPBACK_HOST_NAMES = ("127.0.0.1", "localhost", "::1")
router = APIRouter(prefix="/dev/staff", tags=["dev staff"])


def loopback_host_header(request: Request) -> bool:
    """T2-M3 / finding F4 (DNS rebinding): the `Host` the browser addressed must itself be a loopback name. A page of
    another site whose name was re-pointed to 127.0.0.1 reaches this process from a loopback client, but its requests
    still carry that site's name in `Host`. Port ignored; IPv6 in brackets (`[::1]:8000`)."""
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        name = host[1:].split("]", 1)[0] if "]" in host else ""
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return name in LOOPBACK_HOST_NAMES


class LocalLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staff: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class LocalLoginResponse(BaseModel):
    token: str
    token_type: str = "Bearer"
    expires_at: datetime
    staff_id: str
    roles: list[str]
    second_factor: str = "none (local profile only)"


@router.post("/login", response_model=LocalLoginResponse)
def local_login(body: LocalLoginRequest, request: Request, db: DbSession) -> LocalLoginResponse:
    host = request.client.host if request.client else ""
    if host not in LOOPBACK_CLIENTS:
        raise ApiError(ErrorCode.FORBIDDEN, "The local staff sign-in answers loopback clients only.",
                       details={"reason": "loopback_only"})
    if not loopback_host_header(request):  # T2-M3 / F4
        raise ApiError(ErrorCode.FORBIDDEN, "The local staff sign-in answers requests for a loopback host only.",
                       details={"reason": "host_not_allowed"})
    verifier = getattr(request.app.state, "staff_verifier", None)
    if not isinstance(verifier, LocalStaffVerifier):  # defence in depth: the route is mounted only for `local`
        raise ApiError(ErrorCode.UNAVAILABLE, "The local staff sign-in is not configured.")
    member = db.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == LOCAL_TENANT,
                                                 StaffMember.entra_object_id == body.staff))
    if member is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Unknown local staff key.")
    if not member.active:
        raise ApiError(ErrorCode.FORBIDDEN, "This account is not authorized for ECOHOMELY staff access.")
    roles = sorted(db.scalars(select(StaffRoleGrant.role).where(StaffRoleGrant.staff_id == member.id)))
    token, expires = verifier.issue(member.entra_object_id)
    return LocalLoginResponse(token=token, expires_at=expires, staff_id=member.id, roles=roles)
