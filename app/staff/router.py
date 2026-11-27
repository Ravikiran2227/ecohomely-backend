"""Phase 2.1: who the signed-in staff member is, and what the BACKEND grants.

    GET /api/v1/staff/me       Microsoft Entra ID staff (production realm)
    GET /api/v1/dev/staff/me   the dev `dev-operations:` / `dev-quality:` tokens

The Management App uses this to choose which sections to show. It is
informational: every route still enforces its own role, so a client that
ignores (or forges) this answer gains nothing. Roles come only from
`staff_role_grants` (production) or the dev token's kind (development).
"""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.audit.service import last_event_at, record
from app.auth.dev_actors import ActorRole, get_actor, staff_principal
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.staff.departments import principal_realm, scoped_principal_roles, scoping_of
from app.staff.models import Department, StaffRole
from app.workers.dependencies import DbSession

SIGNED_IN = "staff.signed_in"
SIGNED_IN_AUDIT_GAP = timedelta(minutes=15)

_bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]

router = APIRouter(prefix="/staff", tags=["staff"])  # production (staff realm)
dev_router = APIRouter(prefix="/dev/staff", tags=["dev staff"])


class StaffMe(BaseModel):
    staff_id: str
    roles: list[StaffRole]


class StaffMeV2(StaffMe):
    """T2-M2 (contract E-27 `{id, name, roles[], departments[], my_departments[]}`); `staff_id` is kept for the
    existing console. `roles` are the grants that count under the scoping; `head_of` the departments the person may
    act for as DH; `department_scoping` is `enforced` or `interim` (T-4, loopback MVP only)."""

    id: str
    name: str
    departments: list[Department]
    my_departments: list[Department]
    head_of: list[Department]
    department_scoping: str


@router.get("/me", response_model=StaffMeV2)
def read_me(request: Request, credentials: Credentials, db: DbSession, now: Now) -> StaffMeV2:
    principal = staff_principal(request, credentials)
    scoped = scoped_principal_roles(request.app.state, principal)
    # T2-M3: contract E-27 audit `staff.signed_in` (the console reads /staff/me when a session starts); at most one
    # event per person per SIGNED_IN_AUDIT_GAP so a reload does not flood the log.
    last = last_event_at(db, kind=SIGNED_IN, actor=principal.staff_id)
    if last is None or now - last >= SIGNED_IN_AUDIT_GAP:
        record(db, kind=SIGNED_IN, actor=principal.staff_id, roles=(r.value for r in scoped.roles),
               subject=f"staff:{principal.staff_id}", now=now,
               after={"realm": principal_realm(principal), "department_scoping": scoping_of(request.app.state)})
    departments = sorted(scoped.departments, key=_department_order)
    # my_departments: the console's working selection (P5 AS-02) is not stored yet; all assigned (decision T2-13).
    return StaffMeV2(staff_id=principal.staff_id, id=principal.staff_id, name=principal.display_name,
                     roles=sorted(scoped.roles), departments=departments, my_departments=departments,
                     head_of=sorted(scoped.head_of, key=_department_order), department_scoping=scoping_of(
                         request.app.state))


def _department_order(department: Department) -> int:
    return int(department.value[1:])


@dev_router.get("/me", response_model=StaffMe)
def read_dev_me(request: Request, credentials: Credentials) -> StaffMe:
    actor = get_actor(request, credentials)
    role = {ActorRole.OPERATIONS: StaffRole.OPERATIONS, ActorRole.QUALITY: StaffRole.QUALITY_REVIEWER}.get(actor.role)
    if role is None:
        raise ApiError(ErrorCode.FORBIDDEN, "Not a staff principal.")
    return StaffMe(staff_id=actor.subject, roles=[role])
