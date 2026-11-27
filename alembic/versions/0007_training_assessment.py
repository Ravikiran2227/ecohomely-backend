"""Training assignments and assessment results (Module 28). Qualifications
stay in `worker_qualifications` (Module 25/27); nothing else changes.

Revision ID: 0007_training_assessment
Revises: 0006_dispatch_foundation
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_training_assessment"
down_revision: Union[str, None] = "0006_dispatch_foundation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
TRAINING = ("not_started", "in_progress", "completed", "assessment_required", "approved", "retraining_required")
RESULTS = ("pass", "fail")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "worker_training_assignments",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("course_id", sa.String(100), nullable=False),
        sa.Column("service_id", sa.String(100), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("progress_percent", sa.Integer(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("assessment_ready_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_training_assignments")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"],
                                name=op.f("fk_worker_training_assignments_worker_id_workers"), ondelete="CASCADE"),
        sa.UniqueConstraint("worker_id", "course_id", name="uq_worker_training_assignments_worker_id_course_id"),
        sa.CheckConstraint(_in("status", TRAINING), name=op.f("ck_worker_training_assignments_status_valid")),
        sa.CheckConstraint("progress_percent >= 0 AND progress_percent <= 100",
                           name=op.f("ck_worker_training_assignments_progress_in_range")),
    )
    op.create_table(
        "training_assessments",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("assignment_id", sa.String(64), nullable=False),
        sa.Column("result", sa.String(8), nullable=False),
        sa.Column("assessed_by", sa.String(64), nullable=False),
        sa.Column("assessed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_training_assessments")),
        sa.ForeignKeyConstraint(["assignment_id"], ["worker_training_assignments.id"],
                                name=op.f("fk_training_assessments_assignment_id_worker_training_assignments"),
                                ondelete="CASCADE"),
        sa.CheckConstraint(_in("result", RESULTS), name=op.f("ck_training_assessments_result_valid")),
    )
    op.create_index("ix_training_assessments_assignment_id", "training_assessments", ["assignment_id"])


def downgrade() -> None:
    op.drop_index("ix_training_assessments_assignment_id", table_name="training_assessments")
    op.drop_table("training_assessments")
    op.drop_table("worker_training_assignments")
