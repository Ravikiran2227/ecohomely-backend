"""T2-M2 - staff department assignments (department scoping of grants). Additive only.

- `staff_department_assignments` (new): a staff member's department (P4 section 11: "a role needs the department
  assignment as well as the role"; IAM-STF-002). `is_head` marks the department a DH heads ("own department").
  Written only by an administrator (`python -m app.staff.cli assign-department`).

Downgrade is refused while any assignment exists (they would be lost) and always offline.

Revision ID: 0031_t2_staff_departments
Revises: 0030_t2_consent_ledger
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0031_t2_staff_departments"
down_revision: Union[str, None] = "0030_t2_consent_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEPARTMENTS = ("D1", "D2", "D3", "D4", "D7", "D9", "D10", "D11", "D12")


def upgrade() -> None:
    op.create_table(
        "staff_department_assignments",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("staff_id", sa.String(64), sa.ForeignKey(
            "staff_members.id", ondelete="CASCADE",
            name=op.f("fk_staff_department_assignments_staff_id_staff_members")), nullable=False),
        sa.Column("department", sa.String(4), nullable=False),
        sa.Column("is_head", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("granted_by", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("staff_id", "department", name="uq_staff_department_assignments_staff_id_department"),
        sa.CheckConstraint("department IN (" + ", ".join(repr(d) for d in DEPARTMENTS) + ")",
                           name=op.f("ck_staff_department_assignments_department_valid")),
    )
    op.create_index("ix_staff_department_assignments_staff_id", "staff_department_assignments", ["staff_id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0031 is refused: its data cannot be checked offline.")
    found = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM staff_department_assignments")).scalar_one()
    if found:
        raise RuntimeError(f"Refusing to downgrade 0031: {found} staff department assignments would be lost.")
    op.drop_index("ix_staff_department_assignments_staff_id", table_name="staff_department_assignments")
    op.drop_table("staff_department_assignments")
