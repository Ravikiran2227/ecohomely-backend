"""Handover v1.32 10P item 3 (owner 19 Nov 2026) - departments 13 (Digital Marketing & Social Media) and 14 (In-house
Communication & Chat) with their staff roles `sm` (social media officer, home D13) and `co` (communication officer,
home D14). CHECKs widened, no data change:

- `staff_role_grants.role`                                   + 'sm', 'co'
- `staff_department_assignments.department`, `department_head_proposals.department`   + 'D13', 'D14'
- `work_item_assignments.department`, `department_handoffs.from_department` / `to_department`  + 'D13', 'D14'

None of these tables has SQLite triggers. Downgrade is refused while any such row exists, and always offline.

Revision ID: 0057_t_departments_13_14
Revises: 0056_t_marketing_campaigns
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0057_t_departments_13_14"
down_revision: Union[str, None] = "0056_t_marketing_campaigns"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s",
          "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s", "pk": "pk_%(table_name)s"}
# Frozen at this revision.
ROLES_0056 = ("operations", "quality_reviewer", "cs", "cm", "pm", "bo", "io", "qr", "vo", "tr", "fo", "fa", "dh", "pa",
              "sa", "au", "oc", "mk")
ROLES_0057 = (*ROLES_0056, "sm", "co")
STAFF_DEPTS_0056 = ("D1", "D2", "D3", "D4", "D7", "D8", "D9", "D10", "D11", "D12")
STAFF_DEPTS_0057 = (*STAFF_DEPTS_0056, "D13", "D14")
WORKSPACE_0056 = ("D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8", "D9", "D10", "D11", "D12")
WORKSPACE_0057 = (*WORKSPACE_0056, "D13", "D14")
STAFF_TABLES = ("staff_department_assignments", "department_head_proposals")
NEW = ("D13", "D14")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set(roles: tuple[str, ...], staff_depts: tuple[str, ...], workspace: tuple[str, ...]) -> None:
    with op.batch_alter_table("staff_role_grants", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_staff_role_grants_role_valid"), type_="check")
        batch.create_check_constraint("role_valid", _in("role", roles))
    for table in STAFF_TABLES:
        with op.batch_alter_table(table, naming_convention=NAMING) as batch:
            batch.drop_constraint(op.f(f"ck_{table}_department_valid"), type_="check")
            batch.create_check_constraint("department_valid", _in("department", staff_depts))
    with op.batch_alter_table("work_item_assignments", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_work_item_assignments_department_valid"), type_="check")
        batch.create_check_constraint("department_valid", _in("department", workspace))
    with op.batch_alter_table("department_handoffs", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_department_handoffs_from_valid"), type_="check")
        batch.drop_constraint(op.f("ck_department_handoffs_to_valid"), type_="check")
        batch.create_check_constraint("from_valid", _in("from_department", workspace))
        batch.create_check_constraint("to_valid", _in("to_department", workspace))


def upgrade() -> None:
    _set(ROLES_0057, STAFF_DEPTS_0057, WORKSPACE_0057)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0057 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    new = ", ".join(repr(d) for d in NEW)
    rows = {"staff_role_grants": bind.execute(sa.text(
        "SELECT COUNT(*) FROM staff_role_grants WHERE role IN ('sm', 'co')")).scalar_one()}
    for table in (*STAFF_TABLES, "work_item_assignments"):
        rows[table] = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE department IN ({new})")).scalar_one()
    rows["department_handoffs"] = bind.execute(sa.text(
        f"SELECT COUNT(*) FROM department_handoffs WHERE from_department IN ({new}) OR to_department IN ({new})"
    )).scalar_one()
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0057: SM / CO / D13 / D14 rows would be lost: "
                           f"{ {t: n for t, n in rows.items() if n} }.")
    _set(ROLES_0056, STAFF_DEPTS_0056, WORKSPACE_0056)
