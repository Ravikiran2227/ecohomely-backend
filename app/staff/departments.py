"""T2-M2: department scoping of staff grants (P4 section 11 rule "a role needs the department assignment as well as
the role"; IAM-STF-002; handover v1.22 10F decision on T-4).

`STAFF_DEPARTMENT_SCOPING`:
- `enforced`: a department role is scoped to its home department (CS -> D9, IO -> D4, ...; the grant carries it);
  DH counts only for the departments the person heads (`is_head` assignment), and routes that allow DH for one
  department check `ensure_head_of`; SA, AU and OC are cross-department (P4 section 11A). Required whenever
  APP_ENV=production or the API is not on loopback (`Settings`).
- `interim` (decision T-4, accepted by the project head ONLY for loopback MVP runs): every granted role counts and a
  DH counts as head of every department. `Settings` refuse it in production and off loopback.

Roles still come only from the grants in the database, never from a token."""

from dataclasses import dataclass
from enum import StrEnum

from app.staff.models import Department, StaffRole

R, D = StaffRole, Department


class Scoping(StrEnum):
    INTERIM = "interim"
    ENFORCED = "enforced"


ROLE_HOME_DEPARTMENT: dict[StaffRole, Department] = {
    R.CS: D.D9, R.CM: D.D1, R.PM: D.D2, R.BO: D.D3, R.IO: D.D4, R.QR: D.D10, R.VO: D.D11, R.TR: D.D11,
    R.FO: D.D7, R.FA: D.D7, R.PA: D.D12, R.MK: D.D8, R.SM: D.D13, R.CO: D.D14,
    R.OPERATIONS: D.D4, R.QUALITY_REVIEWER: D.D10,  # legacy Entra roles count as IO / QR (contract section 2)
}
CROSS_DEPARTMENT_ROLES = frozenset({R.SA, R.AU, R.OC})

# P4 section 11A layer 2: never combined in one person (role assignment refuses it).
FORBIDDEN_COMBINATIONS: tuple[tuple[frozenset[StaffRole], str], ...] = (
    (frozenset({R.FO, R.FA}), "FO and FA (finance maker and checker)"),
    (frozenset({R.PA, R.SA}), "PA and SA (master-data proposer and approver)"),
    (frozenset({R.MK, R.FA}), "MK and FA (a marketer never approves their own budget)"),  # P4 R2 (10N)
)
AUDITOR_EXCLUSIVE = R.AU  # AU (read-only) is never combined with any role that edits or approves


@dataclass(frozen=True)
class ScopedRoles:
    roles: frozenset[StaffRole]  # the granted roles that count (before the legacy alias)
    departments: frozenset[Department]  # assigned departments
    head_of: frozenset[Department]  # departments the person may act for as DH


def scope(granted: frozenset[StaffRole], assignments: dict[Department, bool], scoping: str) -> ScopedRoles:
    """`assignments`: department -> is_head (explicit rows). A department role carries its home department (decision
    T2-12: the grant of IO is the D4 assignment), so `departments` = home departments of the granted roles plus the
    explicit assignments. What scoping changes is DH ("own department"): under `enforced` a DH counts only with at
    least one headed department and acts only for those (`head_of`)."""
    heads = frozenset(d for d, head in assignments.items() if head)
    departments = frozenset(assignments) | {ROLE_HOME_DEPARTMENT[r] for r in granted if r in ROLE_HOME_DEPARTMENT}
    if scoping != Scoping.ENFORCED.value:  # interim (T-4): a DH heads every department
        return ScopedRoles(roles=granted, departments=departments,
                           head_of=frozenset(Department) if R.DH in granted else frozenset())
    kept = frozenset(r for r in granted if r != R.DH or heads)
    return ScopedRoles(roles=kept, departments=departments | heads,
                       head_of=heads if R.DH in granted else frozenset())


def scoping_of(app_state: object) -> str:
    """The configured scoping of a running app (`app.state.settings.staff_department_scoping`); `enforced` when the
    setting cannot be read (fail closed)."""
    settings = getattr(app_state, "settings", None)
    return str(getattr(settings, "staff_department_scoping", Scoping.ENFORCED.value))


FIREBASE_TENANT_PREFIX = "firebase:"
LOCAL_TENANT = "local-dev"  # app.auth.local_staff.LOCAL_TENANT (not imported: no auth import cycle)
# T2-M3 (handover 10G): beside Firebase staff sign-in, Microsoft Entra stays accepted for Instant Ops only; an
# Entra sign-in then counts only for these grants (legacy operations/quality_reviewer and IO/QR).
ENTRA_INSTANT_OPS_ROLES = frozenset({R.OPERATIONS, R.QUALITY_REVIEWER, R.IO, R.QR})


def principal_realm(principal: object) -> str:
    tenant = str(getattr(principal, "tenant_id", "") or "")
    if tenant.startswith(FIREBASE_TENANT_PREFIX):
        return "firebase"
    if tenant == LOCAL_TENANT:
        return "local"
    return "entra"


def scoped_principal_roles(app_state: object, principal: object) -> ScopedRoles:
    granted: frozenset[StaffRole] = getattr(principal, "roles")
    verifier = getattr(app_state, "staff_verifier", None)
    if getattr(verifier, "entra_limited_to_instant_ops", False) and principal_realm(principal) == "entra":
        granted = granted & ENTRA_INSTANT_OPS_ROLES
    return scope(granted, getattr(principal, "departments", {}) or {}, scoping_of(app_state))


def combination_problem(roles: frozenset[StaffRole]) -> str | None:
    """Why this set of roles may not be held by one person (P4 section 11A layer 2), or None."""
    for pair, label in FORBIDDEN_COMBINATIONS:
        if pair <= roles:
            return f"{label} are never held by one person"
    if AUDITOR_EXCLUSIVE in roles and len(roles) > 1:
        return "AU (auditor, read-only) is never combined with another role"
    return None
