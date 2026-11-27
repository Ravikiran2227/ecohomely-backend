"""Marketing & Growth step 1 (handover 10N, contract section 17 "Roles") - the staff role `mk` (Marketing Officer) and
the department `D8` (Marketing & Growth). Three CHECKs widened, no data change:

- `staff_role_grants.role`              + 'mk'
- `staff_department_assignments.department` + 'D8'
- `department_head_proposals.department`    + 'D8'

None of these tables has SQLite triggers, so the batch rebuild on SQLite loses nothing. Downgrade is refused while any
`mk` grant or `D8` row exists, and always offline.

Revision ID: 0054_t_marketing_roles
Revises: 0053_t_customer_subscriptions
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0054_t_marketing_roles"
down_revision: Union[str, None] = "0053_t_customer_subscriptions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s",
          "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s", "pk": "pk_%(table_name)s"}
# Frozen at this revision.
ROLES_0053 = ("operations", "quality_reviewer", "cs", "cm", "pm", "bo", "io", "qr", "vo", "tr", "fo", "fa", "dh", "pa",
              "sa", "au", "oc")
ROLES_0054 = (*ROLES_0053, "mk")
DEPARTMENTS_0053 = ("D1", "D2", "D3", "D4", "D7", "D9", "D10", "D11", "D12")
DEPARTMENTS_0054 = ("D1", "D2", "D3", "D4", "D7", "D8", "D9", "D10", "D11", "D12")
DEPARTMENT_TABLES = ("staff_department_assignments", "department_head_proposals")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set(roles: tuple[str, ...], departments: tuple[str, ...]) -> None:
    with op.batch_alter_table("staff_role_grants", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("ck_staff_role_grants_role_valid"), type_="check")
        batch.create_check_constraint("role_valid", _in("role", roles))
    for table in DEPARTMENT_TABLES:
        with op.batch_alter_table(table, naming_convention=NAMING) as batch:
            batch.drop_constraint(op.f(f"ck_{table}_department_valid"), type_="check")
            batch.create_check_constraint("department_valid", _in("department", departments))


def upgrade() -> None:
    _set(ROLES_0054, DEPARTMENTS_0054)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0054 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {"staff_role_grants": bind.execute(sa.text(
        "SELECT COUNT(*) FROM staff_role_grants WHERE role = 'mk'")).scalar_one()}
    for table in DEPARTMENT_TABLES:
        rows[table] = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE department = 'D8'")).scalar_one()
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0054: MK / D8 rows would be lost: "
                           f"{ {t: n for t, n in rows.items() if n} }.")
    _set(ROLES_0053, DEPARTMENTS_0053)
