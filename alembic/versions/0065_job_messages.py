"""Customer-partner messages per job.

Revision ID: 0065_job_messages
Revises: 0064_instant_settings
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0065_job_messages"
down_revision: Union[str, None] = "0064_instant_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "job_messages",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.String(length=64), nullable=False),
        sa.Column("worker_id", sa.String(length=64), nullable=False),
        sa.Column("sender", sa.String(length=8), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("sender IN ('customer', 'partner')", name=op.f("ck_job_messages_sender_valid")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_job_messages_job_id_jobs"),
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_messages")),
    )
    op.create_index("ix_job_messages_job_id", "job_messages", ["job_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_job_messages_job_id", table_name="job_messages")
    op.drop_table("job_messages")
