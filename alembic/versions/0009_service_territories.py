"""Service territories (Module 30): `service_territories`,
`worker_service_territories` (one row per worker+territory) and the
nullable `jobs.territory_id`. Additive only — existing jobs get no
territory, which dispatch treats as "no territory filter".

Revision ID: 0009_service_territories
Revises: 0008_dispatch_reassignment
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_service_territories"
down_revision: Union[str, None] = "0008_dispatch_reassignment"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "service_territories",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_service_territories")),
        sa.UniqueConstraint("code", name="uq_service_territories_code"),
    )
    op.create_table(
        "worker_service_territories",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("territory_id", sa.String(64), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_service_territories")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"],
                                name=op.f("fk_worker_service_territories_worker_id_workers"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["territory_id"], ["service_territories.id"],
                                name=op.f("fk_worker_service_territories_territory_id_service_territories"),
                                ondelete="RESTRICT"),
        sa.UniqueConstraint("worker_id", "territory_id", name="uq_worker_service_territories_worker_id_territory_id"),
    )
    op.create_index("ix_worker_service_territories_territory_id", "worker_service_territories", ["territory_id"])
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("territory_id", sa.String(64), nullable=True))
        batch.create_foreign_key(op.f("fk_jobs_territory_id_service_territories"), "service_territories",
                                 ["territory_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_jobs_territory_id", "jobs", ["territory_id"])


def downgrade() -> None:
    op.drop_index("ix_jobs_territory_id", table_name="jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint(op.f("fk_jobs_territory_id_service_territories"), type_="foreignkey")
        batch.drop_column("territory_id")
    op.drop_index("ix_worker_service_territories_territory_id", table_name="worker_service_territories")
    op.drop_table("worker_service_territories")
    op.drop_table("service_territories")
