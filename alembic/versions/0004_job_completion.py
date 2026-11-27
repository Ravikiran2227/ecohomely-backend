"""Job completion flow: checklist, evidence, customer confirmation, quality
review and quality issues (Module 23).

Revision ID: 0004_job_completion
Revises: 0003_job_actions_and_offers
Create Date: 2026-10-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_job_completion"
down_revision: Union[str, None] = "0003_job_actions_and_offers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
EVIDENCE_TYPES = ("before", "after", "other")
CONFIRMATION_STATUSES = ("pending", "confirmed", "declined")
REVIEW_STATUSES = ("pending", "passed", "failed")
ISSUE_TYPES = ("quality_failure", "customer_complaint", "incomplete_work", "re_clean_required",
               "damage_or_safety")
ISSUE_STATUSES = ("open", "assigned", "in_progress", "resolved", "closed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def _job_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f(f"fk_{table}_job_id_jobs"),
                                   ondelete="CASCADE")


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("checklist_completed_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("evidence_submitted_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "job_checklist_items",
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("item_id", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=True),
        sa.Column("is_required", sa.Boolean(), nullable=False),
        sa.Column("is_completed", sa.Boolean(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("job_id", "item_id", name=op.f("pk_job_checklist_items")),
        _job_fk("job_checklist_items"),
        sa.CheckConstraint("NOT is_completed OR completed_at IS NOT NULL",
                           name=op.f("ck_job_checklist_items_completed_has_time")),
    )

    op.create_table(
        "job_evidence",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("evidence_type", sa.String(16), nullable=False),
        sa.Column("reference", sa.String(500), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_evidence")),
        _job_fk("job_evidence"),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_job_evidence_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.CheckConstraint(_in("evidence_type", EVIDENCE_TYPES), name=op.f("ck_job_evidence_type_valid")),
    )
    op.create_index("ix_job_evidence_job_id", "job_evidence", ["job_id"])

    op.create_table(
        "customer_confirmations",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_customer_confirmations")),
        _job_fk("customer_confirmations"),
        sa.UniqueConstraint("job_id", name=op.f("uq_customer_confirmations_job_id")),
        sa.CheckConstraint(_in("status", CONFIRMATION_STATUSES),
                           name=op.f("ck_customer_confirmations_status_valid")),
        sa.CheckConstraint("status <> 'declined' OR note IS NOT NULL",
                           name=op.f("ck_customer_confirmations_decline_has_reason")),
        sa.CheckConstraint("status = 'pending' OR decided_at IS NOT NULL",
                           name=op.f("ck_customer_confirmations_decision_recorded")),
    )

    op.create_table(
        "quality_issues",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("issue_type", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quality_issues")),
        _job_fk("quality_issues"),
        sa.CheckConstraint(_in("issue_type", ISSUE_TYPES), name=op.f("ck_quality_issues_type_valid")),
        sa.CheckConstraint(_in("status", ISSUE_STATUSES), name=op.f("ck_quality_issues_status_valid")),
    )
    op.create_index("ix_quality_issues_job_id", "quality_issues", ["job_id"])

    op.create_table(
        "quality_reviews",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reviewer_id", sa.String(64), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("issue_id", sa.String(64), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quality_reviews")),
        _job_fk("quality_reviews"),
        sa.ForeignKeyConstraint(["issue_id"], ["quality_issues.id"],
                                name=op.f("fk_quality_reviews_issue_id_quality_issues"), ondelete="RESTRICT"),
        sa.UniqueConstraint("job_id", name=op.f("uq_quality_reviews_job_id")),
        sa.CheckConstraint(_in("status", REVIEW_STATUSES), name=op.f("ck_quality_reviews_status_valid")),
        sa.CheckConstraint("status <> 'failed' OR (note IS NOT NULL AND issue_id IS NOT NULL)",
                           name=op.f("ck_quality_reviews_failure_has_reason_and_issue")),
        sa.CheckConstraint("status = 'pending' OR reviewed_at IS NOT NULL",
                           name=op.f("ck_quality_reviews_decision_recorded")),
    )


def downgrade() -> None:
    op.drop_table("quality_reviews")
    op.drop_index("ix_quality_issues_job_id", table_name="quality_issues")
    op.drop_table("quality_issues")
    op.drop_table("customer_confirmations")
    op.drop_index("ix_job_evidence_job_id", table_name="job_evidence")
    op.drop_table("job_evidence")
    op.drop_table("job_checklist_items")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("evidence_submitted_at")
        batch.drop_column("checklist_completed_at")
