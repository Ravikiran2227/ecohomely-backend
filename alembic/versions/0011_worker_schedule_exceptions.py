"""Worker schedule exceptions (Module 35): `worker_schedule_exceptions` (one
active exception per worker + date, partial unique index) and
`worker_schedule_exception_blocks`. Additive only.

Downgrade drops both tables. It refuses while exception rows exist
(operational data is never dropped silently), unless run with
`-x discard_worker_schedule_exceptions=true`. Offline (--sql) the data
can't be checked, so the flag is required there.

Revision ID: 0011_worker_schedule_exceptions
Revises: 0010_worker_schedules
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0011_worker_schedule_exceptions"
down_revision: Union[str, None] = "0010_worker_schedules"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
EXCEPTION_TYPES = ("day_off", "working_override")
# `alembic -x discard_worker_schedule_exceptions=true downgrade ...`
DISCARD_FLAG = "discard_worker_schedule_exceptions"


def upgrade() -> None:
    op.create_table(
        "worker_schedule_exceptions",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("exception_date", sa.Date(), nullable=False),
        sa.Column("exception_type", sa.String(32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_schedule_exceptions")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"],
                                name=op.f("fk_worker_schedule_exceptions_worker_id_workers"), ondelete="CASCADE"),
        sa.CheckConstraint(f"exception_type IN ({', '.join(repr(t) for t in EXCEPTION_TYPES)})",
                           name=op.f("ck_worker_schedule_exceptions_type_valid")),
    )
    op.create_index("uq_worker_schedule_exceptions_worker_id_date_active", "worker_schedule_exceptions",
                    ["worker_id", "exception_date"], unique=True,
                    postgresql_where=sa.text("active"), sqlite_where=sa.text("active"))
    op.create_index("ix_worker_schedule_exceptions_worker_id_date", "worker_schedule_exceptions",
                    ["worker_id", "exception_date"])
    op.create_table(
        "worker_schedule_exception_blocks",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("exception_id", sa.String(64), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_schedule_exception_blocks")),
        sa.ForeignKeyConstraint(
            ["exception_id"], ["worker_schedule_exceptions.id"],
            name="fk_worker_schedule_exception_blocks_exception",
            ondelete="CASCADE"),
        sa.CheckConstraint("start_time < end_time", name=op.f("ck_worker_schedule_exception_blocks_start_before_end")),
        sa.UniqueConstraint("exception_id", "start_time", "end_time",
                            name="uq_worker_schedule_exception_blocks_block"),
    )


def downgrade() -> None:
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if context.is_offline_mode():
        if not discard:
            raise RuntimeError(f"Offline downgrade of 0011 drops schedule exceptions; pass `-x {DISCARD_FLAG}=true`.")
    else:
        count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM worker_schedule_exceptions")).scalar_one()
        if count and not discard:
            raise RuntimeError(
                f"Refusing to downgrade 0011: {count} worker schedule exception row(s) would be dropped. Back up "
                f"worker_schedule_exceptions and worker_schedule_exception_blocks, then rerun with "
                f"`-x {DISCARD_FLAG}=true`."
            )
    op.drop_table("worker_schedule_exception_blocks")
    op.drop_index("ix_worker_schedule_exceptions_worker_id_date", table_name="worker_schedule_exceptions")
    op.drop_index("uq_worker_schedule_exceptions_worker_id_date_active", table_name="worker_schedule_exceptions")
    op.drop_table("worker_schedule_exceptions")
