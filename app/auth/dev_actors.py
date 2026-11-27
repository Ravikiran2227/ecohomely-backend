"""DEVELOPMENT/TEST ONLY non-worker principals: the customer and the
quality reviewer, whose decisions the Worker App must never make itself.

Tokens (unsigned, like the dev worker tokens):

    dev-customer:<job_id>         the customer of that one job
    dev-customer-account:<customer_id>
                                  a customer ACCOUNT (Module 54 intake: a
                                  `customers` row, not a job)
    dev-quality:<reviewer_id>     a quality reviewer
    dev-operations:<operator_id>  an operations user (dispatch, Module 25)

Wired up only when dev auth is active (never in production); without it the
decision routes are not mounted at all. Phase 2: production Operations and
Quality staff use Microsoft Entra ID on the production routes (see the realm
section below); production customers use `/api/v1/customer/...` (Firebase).
"""

import logging
import re
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Protocol

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict
from app.core.errors import ApiError, ErrorCode

access_logger = logging.getLogger("app.auth.access")

_bearer = HTTPBearer(auto_error=False)
_CHALLENGE = {"WWW-Authenticate": "Bearer"}
_TOKEN = re.compile(
    r"^dev-(?P<role>customer-account|customer|quality|operations):(?P<subject>[A-Za-z0-9_-]{1,64})$")


class ActorRole(StrEnum):
    CUSTOMER = "customer"
    CUSTOMER_ACCOUNT = "customer-account"
    QUALITY = "quality"
    OPERATIONS = "operations"


class Actor(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: ActorRole
    # customer -> the job id they are the customer of; customer-account ->
    # the customer id; quality -> reviewer id; operations -> operator id
    subject: str


class ActorProvider(Protocol):
    def authenticate(self, token: str) -> Actor | None:
        ...


class DevActorAuthProvider:
    def authenticate(self, token: str) -> Actor | None:
        match = _TOKEN.match(token)
        if match is None:
            return None
        return Actor(role=ActorRole(match["role"]), subject=match["subject"])


def get_actor(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Actor:
    """401 without/with an unrecognised token; 403 for a valid *worker*
    token — a worker is never the customer or the quality reviewer."""
    provider: ActorProvider | None = request.app.state.actor_provider
    if provider is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Decision authentication is not configured.")
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    actor = provider.authenticate(credentials.credentials)
    if actor is None:
        worker_provider = request.app.state.auth_provider
        if worker_provider is not None and worker_provider.authenticate(credentials.credentials):
            raise ApiError(ErrorCode.FORBIDDEN, "Workers cannot record customer or quality decisions.")
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE)
    return actor


# --- Phase 2: identity realms ---------------------------------------------------------------------------------
#
# The SAME handlers serve two route sets; the matched route decides which
# identity is accepted, so neither can be used to reach the other:
#
#   /api/v1/dev/...                 the unsigned dev principals above (dev auth only;
#                                   never mounted in production)
#   /api/v1/operations/..., /api/v1/quality/...
#                                   Microsoft Entra ID staff tokens → `staff_members`
#                                   + explicit role grants (app/staff); the actor's
#                                   subject is the staff id from the database
#
# Any other route using a role dependency is refused (fail closed).

# The matched route object's path (with or without the `/api/v1` include
# prefix, depending on the framework version). Production routes are also
# tagged explicitly by `app/api/production_routes.py`.
DEV_ROUTE_PREFIXES = ("/dev/", "/api/v1/dev/")
STAFF_ROUTE_PREFIXES = ("/operations/", "/quality/", "/staff/", "/api/v1/operations/", "/api/v1/quality/",
                        "/api/v1/staff/")
STAFF_REALM = "staff"
REALM_ATTRIBUTE = "ecohomely_realm"


def _realm(request: Request) -> str | None:
    route = request.scope.get("route")
    path = getattr(route, "path", "") or ""
    if getattr(route, REALM_ATTRIBUTE, None) == STAFF_REALM or path.startswith(STAFF_ROUTE_PREFIXES):
        return STAFF_REALM
    if path.startswith(DEV_ROUTE_PREFIXES):
        return "dev"
    return None


def staff_principal(request: Request, credentials: HTTPAuthorizationCredentials | None):  # type: ignore[no-untyped-def]
    """The verified, ACTIVE staff member and their explicit grants (staff
    realm). 503 not configured / keys unavailable, 401 no or invalid token,
    403 unknown or inactive staff. Roles come only from the database."""
    from app.auth.entra import StaffAuthUnavailable, StaffCredentialsInvalid
    from app.auth.firebase_staff import StaffMfaRequired
    from app.db.session import DATABASE_UNAVAILABLE_ERRORS, get_database
    from app.staff.service import resolve_staff

    verifier = getattr(request.app.state, "staff_verifier", None)
    if verifier is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Staff authentication is not configured.")
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    try:
        identity = verifier.verify(credentials.credentials)
    except StaffMfaRequired:  # T2-M2: a Firebase staff sign-in without the TOTP second factor (contract E-27)
        raise ApiError(ErrorCode.UNAUTHORIZED, "A second factor (TOTP) is required for staff access.",
                       details={"reason": "mfa_required"}, headers=_CHALLENGE) from None
    except StaffCredentialsInvalid:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE) from None
    except StaffAuthUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "Staff authentication is temporarily unavailable.") from None
    try:
        with get_database(request).session_factory() as session:
            principal = resolve_staff(session, identity)
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        # Phase 2.9C: an outage is a 503, as through `get_db` — not an unhandled 500.
        # Phase 2.9F: so is an exhausted connection pool.
        raise ApiError(ErrorCode.UNAVAILABLE, "Database is unavailable.") from exc
    if principal is None or not principal.active:
        # T2-M2: the reason (contract E-27 `staff_inactive`); the message is unchanged.
        raise ApiError(ErrorCode.FORBIDDEN, "This account is not authorized for ECOHOMELY staff access.",
                       details={"reason": "staff_inactive" if principal is not None else "staff_unknown"})
    return principal


def _staff_actor(request: Request, credentials: HTTPAuthorizationCredentials | None, role: ActorRole) -> Actor:
    from app.staff.models import StaffRole

    staff_role = {ActorRole.OPERATIONS: StaffRole.OPERATIONS, ActorRole.QUALITY: StaffRole.QUALITY_REVIEWER}.get(role)
    if staff_role is None:  # customer principals never exist in the staff realm
        raise ApiError(ErrorCode.FORBIDDEN, "Not permitted for staff.")
    principal = staff_principal(request, credentials)
    # T-I (E2E): the P4 roles that ARE these functions reach the same routes: Instant Ops (IO) = the operations routes
    # (validate, dispatch, ...), Quality Reviewer (QR) = the quality routes (queue, packet, review).
    accepted = {staff_role, {ActorRole.OPERATIONS: StaffRole.IO, ActorRole.QUALITY: StaffRole.QR}[role]}
    if not accepted & set(principal.roles):
        _role_denied(request, role, f"staff:{principal.staff_id}")
        raise ApiError(ErrorCode.FORBIDDEN, f"Only the {role.value} may make this decision.")
    return Actor(role=role, subject=principal.staff_id)


def _role_denied(request: Request, role: ActorRole, principal: str) -> None:
    """Phase 2.6: an authenticated principal without the route's role (e.g. an
    Operations user on a Quality Reviewer route). Logged for security
    monitoring; the 403 itself is unchanged. Path only — never the token."""
    access_logger.warning("Role denied: principal=%s required=%s %s %s", principal, role.value,
                          request.method, request.url.path)


def require_role(role: ActorRole) -> Callable[..., Actor]:
    def dependency(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> Actor:
        realm = _realm(request)
        if realm == STAFF_REALM:
            return _staff_actor(request, credentials, role)
        if realm != "dev":
            raise ApiError(ErrorCode.UNAVAILABLE, "This route has no identity realm.")
        actor = get_actor(request, credentials)
        if actor.role != role:
            _role_denied(request, role, f"{actor.role.value}:{actor.subject}")
            raise ApiError(ErrorCode.FORBIDDEN, f"Only the {role.value} may make this decision.")
        return actor

    return dependency


CustomerActor = Annotated[Actor, Depends(require_role(ActorRole.CUSTOMER))]
QualityActor = Annotated[Actor, Depends(require_role(ActorRole.QUALITY))]
OperationsActor = Annotated[Actor, Depends(require_role(ActorRole.OPERATIONS))]
