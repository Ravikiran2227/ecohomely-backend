"""Dispatch foundation (Module 25): worker availability, capacity, skills
and qualifications; one pending offer per job+worker; `offered` job event.

Revision ID: 0006_dispatch_foundation
Revises: 0005_job_events
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_dispatch_foundation"
down_revision: Union[str, None] = "0005_job_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
AVAILABILITY = ("available", "unavailable", "on_break")
SKILL_LEVELS = ("basic", "intermediate", "advanced")
SKILL_STATUSES = ("active", "inactive")
TRAINING = ("not_started", "in_progress", "completed", "assessment_required", "approved", "retraining_required")
EVENTS_0005 = (
    "accepted", "journey_started", "arrived", "scope_confirmed", "started", "checklist_completed",
    "evidence_submitted", "customer_confirmed", "quality_review_started", "quality_passed",
    "quality_failed", "offer_rejected", "customer_declined",
)
EVENTS_0006 = ("offered", *EVENTS_0005)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def _worker_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f(f"fk_{table}_worker_id_workers"),
                                   ondelete="CASCADE")


def _set_event_types(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("job_events") as batch:
        batch.drop_constraint(op.f("ck_job_events_type_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_job_events_type_valid"), _in("event_type", values))


def upgrade() -> None:
    op.create_table(
        "worker_availability",
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("worker_id", name=op.f("pk_worker_availability")),
        _worker_fk("worker_availability"),
        sa.CheckConstraint(_in("status", AVAILABILITY), name=op.f("ck_worker_availability_status_valid")),
    )
    op.create_table(
        "worker_capacity",
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("max_capacity", sa.Integer(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("worker_id", name=op.f("pk_worker_capacity")),
        _worker_fk("worker_capacity"),
        sa.CheckConstraint("max_capacity >= 1", name=op.f("ck_worker_capacity_max_capacity_positive")),
    )
    op.create_table(
        "worker_skills",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("service_id", sa.String(100), nullable=False),
        sa.Column("level", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_skills")),
        _worker_fk("worker_skills"),
        sa.UniqueConstraint("worker_id", "service_id", name="uq_worker_skills_worker_id_service_id"),
        sa.CheckConstraint(_in("level", SKILL_LEVELS), name=op.f("ck_worker_skills_level_valid")),
        sa.CheckConstraint(_in("status", SKILL_STATUSES), name=op.f("ck_worker_skills_status_valid")),
    )
    op.create_index("ix_worker_skills_service_id", "worker_skills", ["service_id"])
    op.create_table(
        "worker_qualifications",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("service_id", sa.String(100), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_qualifications")),
        _worker_fk("worker_qualifications"),
        sa.UniqueConstraint("worker_id", "service_id", name="uq_worker_qualifications_worker_id_service_id"),
        sa.CheckConstraint(_in("status", TRAINING), name=op.f("ck_worker_qualifications_status_valid")),
        sa.CheckConstraint("status <> 'approved' OR approved_at IS NOT NULL",
                           name=op.f("ck_worker_qualifications_approval_recorded")),
    )
    op.create_index(
        "uq_job_offers_job_id_worker_id_pending", "job_offers", ["job_id", "worker_id"], unique=True,
        postgresql_where=sa.text("status = 'pending'"), sqlite_where=sa.text("status = 'pending'"),
    )
    _set_event_types(EVENTS_0006)


def downgrade() -> None:
    op.execute("DELETE FROM job_events WHERE event_type = 'offered'")
    _set_event_types(EVENTS_0005)
    op.drop_index("uq_job_offers_job_id_worker_id_pending", table_name="job_offers")
    op.drop_table("worker_qualifications")
    op.drop_index("ix_worker_skills_service_id", table_name="worker_skills")
    op.drop_table("worker_skills")
    op.drop_table("worker_capacity")
    op.drop_table("worker_availability")
