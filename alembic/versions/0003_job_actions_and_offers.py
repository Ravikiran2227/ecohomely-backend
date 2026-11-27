"""Job arrival/scope fields and job offers.

Revision ID: 0003_job_actions_and_offers
Revises: 0002_workers_and_jobs
Create Date: 2026-10-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_job_actions_and_offers"
down_revision: Union[str, None] = "0002_workers_and_jobs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
OFFER_STATUSES = ("pending", "accepted", "rejected", "expired", "cancelled")
PRIORITIES = ("low", "normal", "high", "urgent")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    # batch mode keeps add/drop column reversible on SQLite too.
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("arrived_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("arrival_latitude", sa.Double(), nullable=True))
        batch.add_column(sa.Column("arrival_longitude", sa.Double(), nullable=True))
        batch.add_column(sa.Column("arrival_accuracy_meters", sa.Double(), nullable=True))
        batch.add_column(sa.Column("scope_confirmed_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "job_offers",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("offered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("priority", sa.String(16), nullable=False),
        sa.Column("response_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_offers")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_job_offers_job_id_jobs"),
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"],
                                name=op.f("fk_job_offers_worker_id_workers"), ondelete="CASCADE"),
        sa.CheckConstraint(_in("status", OFFER_STATUSES), name=op.f("ck_job_offers_status_valid")),
        sa.CheckConstraint(_in("priority", PRIORITIES), name=op.f("ck_job_offers_priority_valid")),
        sa.CheckConstraint("expires_at > offered_at", name=op.f("ck_job_offers_expiry_after_offer")),
        sa.CheckConstraint("status <> 'rejected' OR rejection_reason IS NOT NULL",
                           name=op.f("ck_job_offers_rejection_has_reason")),
        sa.CheckConstraint("status = 'pending' OR status = 'cancelled' OR response_at IS NOT NULL",
                           name=op.f("ck_job_offers_response_recorded")),
    )
    op.create_index("ix_job_offers_worker_id_offered_at", "job_offers", ["worker_id", "offered_at"])
    op.create_index("ix_job_offers_job_id", "job_offers", ["job_id"])
    op.create_index(
        "uq_job_offers_job_id_accepted", "job_offers", ["job_id"], unique=True,
        postgresql_where=sa.text("status = 'accepted'"),
        sqlite_where=sa.text("status = 'accepted'"),
    )


def downgrade() -> None:
    op.drop_index("uq_job_offers_job_id_accepted", table_name="job_offers")
    op.drop_index("ix_job_offers_job_id", table_name="job_offers")
    op.drop_index("ix_job_offers_worker_id_offered_at", table_name="job_offers")
    op.drop_table("job_offers")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("scope_confirmed_at")
        batch.drop_column("arrival_accuracy_meters")
        batch.drop_column("arrival_longitude")
        batch.drop_column("arrival_latitude")
        batch.drop_column("arrived_at")
