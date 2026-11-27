"""Workers and jobs.

Revision ID: 0002_workers_and_jobs
Revises: 0001_baseline
Create Date: 2026-10-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_workers_and_jobs"
down_revision: Union[str, None] = "0001_baseline"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies of the enum values at this revision (migrations must not
# change meaning if app enums change later).
WORKFORCE_TYPES = ("employee", "vendor_worker")
JOB_STATUSES = (
    "requested", "validated", "ready_for_dispatch", "offered", "assigned",
    "accepted", "en_route", "arrived", "scope_confirmed", "in_progress",
    "checklist_completed", "evidence_submitted", "customer_confirmation",
    "quality_review", "re_clean_required", "quality_passed", "completed",
)
JOB_PRIORITIES = ("low", "normal", "high", "urgent")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "workers",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("workforce_type", sa.String(32), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("phone", sa.String(32), nullable=False),
        sa.Column("service_category", sa.String(100), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workers")),
        sa.UniqueConstraint("phone", name=op.f("uq_workers_phone")),
        sa.CheckConstraint(_in("workforce_type", WORKFORCE_TYPES), name=op.f("ck_workers_workforce_type_valid")),
    )
    op.create_table(
        "jobs",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("assigned_worker_id", sa.String(64), nullable=True),
        sa.Column("customer_name", sa.String(200), nullable=False),
        sa.Column("service_category", sa.String(100), nullable=False),
        sa.Column("package_name", sa.String(200), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=True),
        sa.Column("address", sa.String(300), nullable=False),
        sa.Column("area", sa.String(100), nullable=False),
        sa.Column("latitude", sa.Double(), nullable=False),
        sa.Column("longitude", sa.Double(), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("estimated_duration_minutes", sa.Integer(), nullable=False),
        sa.Column("priority", sa.String(16), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
        sa.ForeignKeyConstraint(
            ["assigned_worker_id"], ["workers.id"],
            name=op.f("fk_jobs_assigned_worker_id_workers"), ondelete="RESTRICT",
        ),
        sa.CheckConstraint(_in("status", JOB_STATUSES), name=op.f("ck_jobs_status_valid")),
        sa.CheckConstraint(_in("priority", JOB_PRIORITIES), name=op.f("ck_jobs_priority_valid")),
        sa.CheckConstraint("estimated_duration_minutes > 0", name=op.f("ck_jobs_duration_positive")),
    )
    op.create_index(
        "ix_jobs_assigned_worker_id_scheduled_at", "jobs", ["assigned_worker_id", "scheduled_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_assigned_worker_id_scheduled_at", table_name="jobs")
    op.drop_table("jobs")
    op.drop_table("workers")
