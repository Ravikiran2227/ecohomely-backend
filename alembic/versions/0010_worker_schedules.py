"""Worker work schedule (Module 34): `worker_schedule_entries`. Additive only.

Downgrade drops the table. It refuses while schedule rows exist (operational
data is never dropped silently), unless run with
`-x discard_worker_schedules=true`. Offline (--sql) the data can't be
checked, so the flag is required there.

Revision ID: 0010_worker_schedules
Revises: 0009_service_territories
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0010_worker_schedules"
down_revision: Union[str, None] = "0009_service_territories"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# `alembic -x discard_worker_schedules=true downgrade ...`
DISCARD_FLAG = "discard_worker_schedules"


def upgrade() -> None:
    op.create_table(
        "worker_schedule_entries",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("day_of_week", sa.Integer(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_schedule_entries")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_worker_schedule_entries_worker_id_workers"),
                                ondelete="CASCADE"),
        sa.CheckConstraint("day_of_week >= 0 AND day_of_week <= 6",
                           name=op.f("ck_worker_schedule_entries_day_of_week_valid")),
        sa.CheckConstraint("start_time < end_time", name=op.f("ck_worker_schedule_entries_start_before_end")),
        sa.UniqueConstraint("worker_id", "day_of_week", "start_time", "end_time",
                            name="uq_worker_schedule_entries_block"),
    )
    op.create_index("ix_worker_schedule_entries_worker_id_day_of_week", "worker_schedule_entries",
                    ["worker_id", "day_of_week"])


def downgrade() -> None:
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if context.is_offline_mode():
        if not discard:
            raise RuntimeError(f"Offline downgrade of 0010 drops worker schedules; pass `-x {DISCARD_FLAG}=true`.")
    else:
        count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM worker_schedule_entries")).scalar_one()
        if count and not discard:
            raise RuntimeError(
                f"Refusing to downgrade 0010: {count} worker schedule row(s) would be dropped. Back up "
                f"worker_schedule_entries, then rerun with `-x {DISCARD_FLAG}=true`."
            )
    op.drop_index("ix_worker_schedule_entries_worker_id_day_of_week", table_name="worker_schedule_entries")
    op.drop_table("worker_schedule_entries")
