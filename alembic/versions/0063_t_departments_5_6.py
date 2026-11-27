"""Risk R-G (owner, 23 Nov 2026): departments 5 (Supplier & Vendor Management) and 6 (Materials &
Inventory Management) become real departments in the staff schema.

WHAT WAS WRONG. The schema already knew D5 and D6 on the *workspace* side — `work_item_assignments`
and `department_handoffs` have allowed them since before 0057 — but not on the *staff* side. So work
could be routed to D5 or D6 and then handed to nobody: no staff member could be assigned to either,
and no head could be proposed for them. The console read that as a department with no people and
rendered a shell, which is what the D5/D6 defect describes.

The owner's answer was to keep fourteen departments, so the staff lists are widened to match the
workspace lists that already allow them.

  `staff_department_assignments.department`   + 'D5', 'D6'
  `department_head_proposals.department`       + 'D5', 'D6'

NO NEW ROLES. D5 and D6 have no role of their own yet, and inventing one would be inventing product.
They are run by a department head (`dh`) with the existing roles, exactly as a department with no
specialist role is run today. When their own roles are specified, they get their own migration.

NOTHING ELSE CHANGES. The workspace CHECKs already allow D5 and D6, so they are left alone. No data
is written or moved. None of these tables has SQLite triggers.

Downgrade is refused while any D5 or D6 staff row exists, and always offline — the same rule 0057
uses, for the same reason: the rows cannot be checked without a live connection.

Revision ID: 0063_t_departments_5_6
Revises: 0062_t_referrals
Create Date: 2026-11-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0063_t_departments_5_6"
down_revision: Union[str, None] = "0062_t_referrals"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s",
          "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s", "pk": "pk_%(table_name)s"}

# Frozen at this revision. The staff list as 0057 left it, and the same list with D5 and D6, ordered
# as the blueprint numbers them so the constraint reads in department order.
STAFF_DEPTS_0057 = ("D1", "D2", "D3", "D4", "D7", "D8", "D9", "D10", "D11", "D12", "D13", "D14")
STAFF_DEPTS_0063 = ("D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8", "D9", "D10", "D11", "D12", "D13", "D14")
STAFF_TABLES = ("staff_department_assignments", "department_head_proposals")
NEW = ("D5", "D6")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set(staff_depts: tuple[str, ...]) -> None:
    for table in STAFF_TABLES:
        with op.batch_alter_table(table, naming_convention=NAMING) as batch:
            batch.drop_constraint(op.f(f"ck_{table}_department_valid"), type_="check")
            batch.create_check_constraint("department_valid", _in("department", staff_depts))


def upgrade() -> None:
    _set(STAFF_DEPTS_0063)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0063 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    new = ", ".join(repr(d) for d in NEW)
    rows = {table: bind.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE department IN ({new})")).scalar_one()
            for table in STAFF_TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0063: D5 / D6 staff rows would be lost: "
                           f"{ {t: n for t, n in rows.items() if n} }.")
    _set(STAFF_DEPTS_0057)
