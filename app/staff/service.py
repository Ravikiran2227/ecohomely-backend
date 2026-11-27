"""Phase 2: staff identity resolution and role grants.

`resolve_staff` turns a VERIFIED Entra identity into the staff member and
their explicitly granted roles. Unknown or inactive staff have no roles.
Grants change only through `grant_role` / `revoke_role`, which only the
administrator CLI (`app/staff/cli.py`) calls — never an HTTP route.
"""

from dataclasses import dataclass, field
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.entra import StaffIdentity
from app.staff.departments import combination_problem
from app.staff.models import Department, StaffDepartmentAssignment, StaffMember, StaffRole, StaffRoleGrant


@dataclass(frozen=True)
class StaffPrincipal:
    staff_id: str
    active: bool
    roles: frozenset[StaffRole]
    # T2-M2: department assignments (department -> is_head) and the display name, for scoping and `/staff/me`.
    departments: dict[Department, bool] = field(default_factory=dict)
    display_name: str = ""
    # T2-M3: the verified identity's tenant (`firebase:<project>`, the Entra tenant id, or the local tenant), so the
    # staff realm knows which provider signed the person in (Entra counts only for Instant Ops beside Firebase).
    tenant_id: str = ""


class RoleCombinationRefused(ValueError):
    """P4 section 11A layer 2: a set of roles one person may never hold."""


def resolve_staff(db: Session, identity: StaffIdentity) -> StaffPrincipal | None:
    """The staff member the verified (tenant, object id) is, or None."""
    member = db.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == identity.tenant_id,
                                                 StaffMember.entra_object_id == identity.object_id))
    if member is None:
        return None
    roles = frozenset(StaffRole(role) for role in db.scalars(
        select(StaffRoleGrant.role).where(StaffRoleGrant.staff_id == member.id)))
    departments = {Department(a.department): a.is_head for a in db.scalars(
        select(StaffDepartmentAssignment).where(StaffDepartmentAssignment.staff_id == member.id))}
    return StaffPrincipal(staff_id=member.id, active=member.active, roles=roles, departments=departments,
                          display_name=member.display_name, tenant_id=identity.tenant_id)


def assign_department(db: Session, member: StaffMember, department: Department, *, head: bool,
                      granted_by: str) -> bool:
    """T2-M2: True if the assignment was created or its head flag changed; False if it already was so."""
    row = db.scalar(select(StaffDepartmentAssignment).where(StaffDepartmentAssignment.staff_id == member.id,
                                                            StaffDepartmentAssignment.department == department.value))
    if row is not None:
        if row.is_head == head:
            return False
        row.is_head, row.granted_by = head, granted_by
        db.flush()
        return True
    db.add(StaffDepartmentAssignment(id=f"dept-{uuid4().hex}", staff_id=member.id, department=department.value,
                                     is_head=head, granted_by=granted_by))
    db.flush()
    return True


def unassign_department(db: Session, member: StaffMember, department: Department) -> bool:
    row = db.scalar(select(StaffDepartmentAssignment).where(StaffDepartmentAssignment.staff_id == member.id,
                                                            StaffDepartmentAssignment.department == department.value))
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


def upsert_staff_member(db: Session, tenant_id: str, object_id: str, display_name: str) -> StaffMember:
    member = db.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == tenant_id,
                                                 StaffMember.entra_object_id == object_id))
    if member is None:
        member = StaffMember(id=f"stf-{uuid4().hex}", entra_tenant_id=tenant_id, entra_object_id=object_id,
                             display_name=display_name, active=True)
        db.add(member)
        db.flush()
    else:
        member.display_name = display_name
    return member


def grant_role(db: Session, member: StaffMember, role: StaffRole, granted_by: str) -> bool:
    """True if the role was granted now; False if it already was. T2-M2: refuses a forbidden combination
    (P4 section 11A layer 2: FO+FA, PA+SA, AU with anything) with `RoleCombinationRefused`."""
    existing = db.scalar(select(StaffRoleGrant).where(StaffRoleGrant.staff_id == member.id,
                                                      StaffRoleGrant.role == role.value))
    if existing is not None:
        return False
    held = frozenset(StaffRole(r) for r in db.scalars(select(StaffRoleGrant.role)
                                                       .where(StaffRoleGrant.staff_id == member.id)))
    problem = combination_problem(held | {role})
    if problem is not None:
        raise RoleCombinationRefused(problem)
    db.add(StaffRoleGrant(id=f"grant-{uuid4().hex}", staff_id=member.id, role=role.value, granted_by=granted_by))
    db.flush()
    return True


def revoke_role(db: Session, member: StaffMember, role: StaffRole) -> bool:
    grant = db.scalar(select(StaffRoleGrant).where(StaffRoleGrant.staff_id == member.id,
                                                   StaffRoleGrant.role == role.value))
    if grant is None:
        return False
    db.delete(grant)
    db.flush()
    return True
