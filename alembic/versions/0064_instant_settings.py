"""Admin-set Instant prices, discount/cancellation rules and offers (owner, 2026-12-22).

Revision ID: 0064_instant_settings
Revises: 0063_t_departments_5_6
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0064_instant_settings"
down_revision: Union[str, None] = "0063_t_departments_5_6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "instant_settings",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.String(length=100), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_instant_settings_single_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instant_settings")),
    )


def downgrade() -> None:
    op.drop_table("instant_settings")
