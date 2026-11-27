"""Phase 2: administrator tool for staff access (never an HTTP route).

    python -m app.staff.cli grant  --tenant <tid> --object-id <oid> --name "<name>" --role operations --by "<admin>"
    python -m app.staff.cli revoke --tenant <tid> --object-id <oid> --role quality_reviewer
    python -m app.staff.cli deactivate --tenant <tid> --object-id <oid>
    python -m app.staff.cli activate   --tenant <tid> --object-id <oid>
    python -m app.staff.cli list
    python -m app.staff.cli assign-department   --tenant <tid> --object-id <oid> --department D4 [--head] --by "<admin>"
    python -m app.staff.cli unassign-department --tenant <tid> --object-id <oid> --department D4

T2-M2: Firebase staff (STAFF_AUTH_PROVIDER=firebase) use `--tenant firebase:<project id>` and the Firebase uid as
`--object-id`. A grant that would give one person a forbidden combination (FO+FA, PA+SA, AU with anything; P4
section 11A) is refused and nothing is written. `--head` makes the person head of that department (what DH acts
for under the enforced department scoping).

Runs against DATABASE_URL (the backend's own configuration). The tenant id
and object id come from Microsoft Entra ID (the user's "Object ID" in the
tenant's Users blade); they are identifiers, not secrets. Each role is granted
explicitly — `operations` and `quality_reviewer` are independent.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select

from app.audit.service import record
from app.db.session import Database
from app.staff.models import Department, StaffDepartmentAssignment, StaffMember, StaffRole, StaffRoleGrant
from app.staff.service import (
    RoleCombinationRefused,
    assign_department,
    grant_role,
    revoke_role,
    unassign_department,
    upsert_staff_member,
)


UNNAMED = "unnamed administrator"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.staff.cli", description="Manage ECOHOMELY staff access.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("grant", "revoke", "deactivate", "activate"):
        command = commands.add_parser(name)
        command.add_argument("--tenant", required=True, help="Entra tenant id (tid)")
        command.add_argument("--object-id", required=True, help="the user's Entra object id (oid)")
        if name == "grant":
            command.add_argument("--name", required=True, help="display name (audit only)")
            command.add_argument("--by", required=True, help="who grants it (audit only)")
        else:  # T2-M3: optional, recorded in the audit log
            command.add_argument("--by", default=UNNAMED, help="who does it (audit only)")
        if name in ("grant", "revoke"):
            command.add_argument("--role", required=True, choices=[r.value for r in StaffRole])
    for name in ("assign-department", "unassign-department"):
        command = commands.add_parser(name)
        command.add_argument("--tenant", required=True, help="Entra tenant id, or firebase:<project id>")
        command.add_argument("--object-id", required=True, help="the user's Entra object id or Firebase uid")
        command.add_argument("--department", required=True, choices=[d.value for d in Department])
        if name == "assign-department":
            command.add_argument("--head", action="store_true", help="the person heads this department (DH)")
            command.add_argument("--by", required=True, help="who assigns it (audit only)")
        else:
            command.add_argument("--by", default=UNNAMED, help="who does it (audit only)")
    commands.add_parser("list")
    return parser


def _member(session, tenant: str, object_id: str) -> StaffMember | None:  # type: ignore[no-untyped-def]
    return session.scalar(select(StaffMember).where(StaffMember.entra_tenant_id == tenant,
                                                    StaffMember.entra_object_id == object_id))


def main(argv: Sequence[str] | None = None, *, database: Database | None = None) -> int:
    args = _parser().parse_args(argv)
    if database is None:
        from app.core.config import get_settings

        database = Database(get_settings().database_url)
    try:
        return _run(args, database)
    except RoleCombinationRefused as refused:  # the transaction was rolled back: nothing written
        print(f"Refused: {refused}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace, database: Database) -> int:
    with database.session_factory() as session, session.begin():
        if args.command == "list":
            for member in session.scalars(select(StaffMember).order_by(StaffMember.display_name)):
                roles = sorted(session.scalars(select(StaffRoleGrant.role).where(StaffRoleGrant.staff_id == member.id)))
                departments = sorted(
                    f"{a.department}{'(head)' if a.is_head else ''}" for a in session.scalars(
                        select(StaffDepartmentAssignment).where(StaffDepartmentAssignment.staff_id == member.id)))
                state = "active" if member.active else "INACTIVE"
                print(f"{member.id}\t{member.display_name}\t{state}\t{','.join(roles) or '-'}"
                      f"\t{','.join(departments) or '-'}")
            return 0
        actor = f"cli:{args.by.strip() or UNNAMED}"

        def audit(kind: str, member: StaffMember, *, department: str | None = None,
                  after: dict[str, object] | None = None) -> None:  # T2-M3: every change is in the audit log
            record(session, kind=kind, actor=actor[:128], subject=f"staff:{member.id}", department=department,
                   now=datetime.now(UTC), after=after)

        if args.command == "grant":
            member = upsert_staff_member(session, args.tenant.strip(), args.object_id.strip(), args.name.strip())
            granted = grant_role(session, member, StaffRole(args.role), args.by.strip())
            if granted:
                audit("staff.role_granted", member, after={"role": args.role})
            print(f"{member.id}: {args.role} {'granted' if granted else 'already granted'}")
            return 0
        member = _member(session, args.tenant.strip(), args.object_id.strip())
        if member is None:
            print("No such staff member.", file=sys.stderr)
            return 1
        if args.command == "assign-department":
            changed = assign_department(session, member, Department(args.department), head=args.head,
                                        granted_by=args.by.strip())
            if changed:
                audit("staff.department_assigned", member, department=args.department,
                      after={"department": args.department, "is_head": args.head})
            label = f"{args.department}{' (head)' if args.head else ''}"
            print(f"{member.id}: {label} {'assigned' if changed else 'already assigned'}")
        elif args.command == "unassign-department":
            removed = unassign_department(session, member, Department(args.department))
            if removed:
                audit("staff.department_unassigned", member, department=args.department,
                      after={"department": args.department})
            print(f"{member.id}: {args.department} {'unassigned' if removed else 'was not assigned'}")
        elif args.command == "revoke":
            revoked = revoke_role(session, member, StaffRole(args.role))
            if revoked:
                audit("staff.role_revoked", member, after={"role": args.role})
            print(f"{member.id}: {args.role} {'revoked' if revoked else 'was not granted'}")
        else:
            active = args.command == "activate"
            if member.active != active:
                audit("staff.activated" if active else "staff.deactivated", member, after={"active": active})
            member.active = active
            print(f"{member.id}: {'active' if member.active else 'inactive'}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
