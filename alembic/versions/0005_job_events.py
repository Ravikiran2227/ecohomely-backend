"""Job event history / audit trail (Module 24).

Revision ID: 0005_job_events
Revises: 0004_job_completion
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_job_events"
down_revision: Union[str, None] = "0004_job_completion"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
EVENT_TYPES = (
    "accepted", "journey_started", "arrived", "scope_confirmed", "started", "checklist_completed",
    "evidence_submitted", "customer_confirmed", "quality_review_started", "quality_passed",
    "quality_failed", "offer_rejected", "customer_declined",
)
ACTOR_TYPES = ("worker", "customer", "quality_reviewer", "system")
JOB_STATUSES = (
    "requested", "validated", "ready_for_dispatch", "offered", "assigned", "accepted", "en_route",
    "arrived", "scope_confirmed", "in_progress", "checklist_completed", "evidence_submitted",
    "customer_confirmation", "quality_review", "re_clean_required", "quality_passed", "completed",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "job_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("from_status", sa.String(32), nullable=True),
        sa.Column("to_status", sa.String(32), nullable=True),
        sa.Column("actor_type", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("metadata", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_events")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_job_events_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.CheckConstraint(_in("event_type", EVENT_TYPES), name=op.f("ck_job_events_type_valid")),
        sa.CheckConstraint(_in("actor_type", ACTOR_TYPES), name=op.f("ck_job_events_actor_type_valid")),
        sa.CheckConstraint(f"from_status IS NULL OR {_in('from_status', JOB_STATUSES)}",
                           name=op.f("ck_job_events_from_status_valid")),
        sa.CheckConstraint(f"to_status IS NULL OR {_in('to_status', JOB_STATUSES)}",
                           name=op.f("ck_job_events_to_status_valid")),
        sa.CheckConstraint("actor_type NOT IN ('worker', 'quality_reviewer') OR actor_id IS NOT NULL",
                           name=op.f("ck_job_events_actor_identified")),
    )
    op.create_index("ix_job_events_job_id_created_at", "job_events", ["job_id", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_job_events_job_id_created_at", table_name="job_events")
    op.drop_table("job_events")
