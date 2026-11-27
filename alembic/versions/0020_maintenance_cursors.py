"""Maintenance cursors (Phase 2.7.1). Additive only.

`maintenance_cursors`: where a resumable maintenance pass stands (the
evidence integrity check), so scheduled runs continue where the previous one
stopped instead of re-checking the same first objects. Nothing is backfilled.
Downgrade drops the table: losing a cursor only means the next pass starts
from the beginning (the check is read-only).

Revision ID: 0020_maintenance_cursors
Revises: 0019_access_denials_maint_locks
Create Date: 2026-10-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020_maintenance_cursors"
down_revision: Union[str, None] = "0019_access_denials_maint_locks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "maintenance_cursors",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("position", sa.String(64), nullable=True),
        sa.Column("pass_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_pass_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_run_id", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_maintenance_cursors")),
    )


def downgrade() -> None:
    op.drop_table("maintenance_cursors")
