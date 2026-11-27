"""C1 section 3 T item 1 (handover 10O) - department workspaces.

- `work_item_assignments`: who works on a queue item (kind + ref, one row per item; claim = compare-and-set).
- `department_handoffs`: handoffs between the 12 departments (sent / accepted / done / returned), no contact data.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0050_t_department_workspace
Revises: 0049_t_review_moderation
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0050_t_department_workspace"
down_revision: Union[str, None] = "0049_t_review_moderation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("work_item_assignments", "department_handoffs")
DEPARTMENTS = ("D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8", "D9", "D10", "D11", "D12")
STATES = ("sent", "accepted", "done", "returned")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "work_item_assignments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("item_kind", sa.String(32), nullable=False),
        sa.Column("item_ref", sa.String(128), nullable=False),
        sa.Column("department", sa.String(4), nullable=False),
        sa.Column("assignee_id", sa.String(64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("claimed_at", TZ, nullable=True),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("item_kind", "item_ref", name="uq_work_item_assignments_item"),
        sa.CheckConstraint(_in("department", DEPARTMENTS), name=op.f("ck_work_item_assignments_department_valid")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_work_item_assignments_version_valid")),
    )
    op.create_index("ix_work_item_assignments_assignee", "work_item_assignments", ["assignee_id"])
    op.create_index("ix_work_item_assignments_department", "work_item_assignments", ["department"])
    op.create_table(
        "department_handoffs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("from_department", sa.String(4), nullable=False),
        sa.Column("to_department", sa.String(4), nullable=False),
        sa.Column("item_type", sa.String(32), nullable=True),
        sa.Column("item_ref", sa.String(128), nullable=True),
        sa.Column("note", sa.String(500), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("accepted_by", sa.String(64), nullable=True),
        sa.Column("accepted_at", TZ, nullable=True),
        sa.Column("done_by", sa.String(64), nullable=True),
        sa.Column("done_at", TZ, nullable=True),
        sa.Column("done_note", sa.String(500), nullable=True),
        sa.Column("returned_by", sa.String(64), nullable=True),
        sa.Column("returned_at", TZ, nullable=True),
        sa.Column("return_reason_code", sa.String(64), nullable=True),
        sa.Column("return_note", sa.String(500), nullable=True),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint(_in("from_department", DEPARTMENTS), name=op.f("ck_department_handoffs_from_valid")),
        sa.CheckConstraint(_in("to_department", DEPARTMENTS), name=op.f("ck_department_handoffs_to_valid")),
        sa.CheckConstraint("from_department <> to_department", name=op.f("ck_department_handoffs_two_departments")),
        sa.CheckConstraint(_in("state", STATES), name=op.f("ck_department_handoffs_state_valid")),
        sa.CheckConstraint("(item_type IS NULL) = (item_ref IS NULL)", name=op.f("ck_department_handoffs_item_pair")),
        sa.CheckConstraint("length(trim(note)) > 0", name=op.f("ck_department_handoffs_note_not_blank")),
        sa.CheckConstraint("(state = 'sent') OR accepted_by IS NOT NULL OR state = 'returned'",
                           name=op.f("ck_department_handoffs_accepted_recorded")),
        sa.CheckConstraint("(state = 'done') = (done_at IS NOT NULL)", name=op.f("ck_department_handoffs_done_recorded")),
        sa.CheckConstraint("(state = 'returned') = (returned_at IS NOT NULL AND return_reason_code IS NOT NULL)",
                           name=op.f("ck_department_handoffs_returned_recorded")),
    )
    op.create_index("ix_department_handoffs_to_state", "department_handoffs",
                    ["to_department", "state", "created_at"])
    op.create_index("ix_department_handoffs_from_state", "department_handoffs",
                    ["from_department", "state", "created_at"])
    op.create_index("ix_department_handoffs_item", "department_handoffs", ["item_type", "item_ref"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0050 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0050: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
