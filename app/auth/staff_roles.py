"""T-M1a: P4 role checks for the production staff realm (contract section 2; P4 matrix section 11).

A staff member holds explicit role grants (`staff_role_grants`). The legacy Entra roles count as `operations` ->
IO and `quality_reviewer` -> QR. A route names the P4 roles allowed to call it; anyone else is refused 403
`forbidden` with `details.reason = role_required` and the denial is logged (path only, never the token)."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict

from app.auth.dev_actors import STAFF_REALM, _realm, access_logger, staff_principal
from app.core.errors import ApiError, ErrorCode
from app.staff.departments import Scoping, scoped_principal_roles
from app.staff.models import Department, StaffRole

_bearer = HTTPBearer(auto_error=False)
LEGACY_ALIAS = {StaffRole.OPERATIONS: StaffRole.IO, StaffRole.QUALITY_REVIEWER: StaffRole.QR}


class StaffActor(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    subject: str  # the staff id: the actor recorded in audit rows
    roles: frozenset[StaffRole]
    # T2-M2: departments this person may act for as DH, and the scoping mode (`interim` = T-4, loopback MVP only).
    head_of: frozenset[Department] = frozenset()
    scoping: str = Scoping.ENFORCED.value


def require_staff_role(*allowed: StaffRole, legacy_alias: bool = True) -> Callable[..., StaffActor]:
    """`legacy_alias=False`: the legacy `operations` / `quality_reviewer` grants do not count as IO / QR here."""
    def dependency(request: Request,
                   credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> StaffActor:
        if _realm(request) != STAFF_REALM:  # fail closed: never reachable through another realm
            raise ApiError(ErrorCode.UNAVAILABLE, "This route has no identity realm.")
        principal = staff_principal(request, credentials)
        # T2-M2: department scoping of grants (enforced: a role counts only with its department assignment).
        scoped = scoped_principal_roles(request.app.state, principal)
        effective = frozenset(LEGACY_ALIAS.get(role, role) if legacy_alias else role for role in scoped.roles)
        if not effective & set(allowed):
            access_logger.warning("Role denied: principal=staff:%s required=%s %s %s", principal.staff_id,
                                  "/".join(sorted(r.value for r in allowed)), request.method, request.url.path)
            raise ApiError(ErrorCode.FORBIDDEN, "Your role is not allowed to do this.",
                           details={"reason": "role_required"})
        return StaffActor(subject=principal.staff_id, roles=effective, head_of=scoped.head_of,
                          scoping=str(request.app.state.settings.staff_department_scoping))

    return dependency


def acts_as_head_of(actor: StaffActor, department: Department) -> bool:
    """T2-M2: whether `actor` may act as DH for `department` ("own department", P4 section 11). Under the interim
    scoping (T-4) every DH heads every department; under `enforced` only the departments they are assigned to head."""
    return StaffRole.DH in actor.roles and department in actor.head_of


def ensure_head_of(actor: StaffActor, department: Department, *, unless: frozenset[StaffRole] = frozenset()) -> None:
    """T2-M2: refuse (403 `department_scope`) unless `actor` heads `department` or holds one of `unless` (e.g. SA,
    OC for routes that also allow them). For routes that allow DH for one department only, e.g. Instant pincode
    approvals (D4) or Regular ones (D3)."""
    if actor.roles & unless or acts_as_head_of(actor, department):
        return
    raise ApiError(ErrorCode.FORBIDDEN, "You may act only for your own department.",
                   details={"reason": "department_scope", "department": department.value})
