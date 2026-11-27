"""T-M2b - live travel tracking (contract S7). Three new tables, no change to existing ones.

- `job_location_points` (E-61): the partner's position points, accepted only while the job is `en_route`;
- `job_share_links` (E-63): the customer's share-my-trip links (the token's SHA-256 only);
- `job_share_views` (E-64): every view of a share link is logged.

Downgrade is refused while any of the tables holds rows (the location and share-view audit data would be lost) and always
offline.

Revision ID: 0038_t_tracking
Revises: 0037_t2_sos
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0038_t_tracking"
down_revision: Union[str, None] = "0037_t2_sos"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("job_share_views", "job_share_links", "job_location_points")


def upgrade() -> None:
    op.create_table(
        "job_location_points",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_job_location_points_job_id_jobs")), nullable=False),
        sa.Column("worker_id", sa.String(64), sa.ForeignKey(
            "workers.id", ondelete="RESTRICT", name=op.f("fk_job_location_points_worker_id_workers")), nullable=False),
        sa.Column("latitude", sa.Double(), nullable=False),
        sa.Column("longitude", sa.Double(), nullable=False),
        sa.Column("accuracy_m", sa.Double(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", "recorded_at", name="uq_job_location_points_job_id_recorded_at"),
        sa.CheckConstraint("latitude BETWEEN -90 AND 90", name=op.f("ck_job_location_points_latitude_valid")),
        sa.CheckConstraint("longitude BETWEEN -180 AND 180", name=op.f("ck_job_location_points_longitude_valid")),
        sa.CheckConstraint("accuracy_m IS NULL OR accuracy_m >= 0", name=op.f("ck_job_location_points_accuracy_valid")),
    )
    op.create_index("ix_job_location_points_job_id_recorded_at", "job_location_points", ["job_id", "recorded_at"])

    op.create_table(
        "job_share_links",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_job_share_links_job_id_jobs")), nullable=False),
        sa.Column("customer_id", sa.String(64), sa.ForeignKey(
            "customers.id", ondelete="RESTRICT", name=op.f("fk_job_share_links_customer_id_customers")),
            nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("token_hash", name=op.f("uq_job_share_links_token_hash")),
    )
    op.create_index("ix_job_share_links_job_id", "job_share_links", ["job_id"])

    op.create_table(
        "job_share_views",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("link_id", sa.String(64), sa.ForeignKey(
            "job_share_links.id", ondelete="RESTRICT", name=op.f("fk_job_share_views_link_id_job_share_links")),
            nullable=False),
        sa.Column("viewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(8), nullable=False),
        sa.CheckConstraint("outcome IN ('shown', 'ended', 'revoked')", name=op.f("ck_job_share_views_outcome_valid")),
    )
    op.create_index("ix_job_share_views_link_id", "job_share_views", ["link_id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0038 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    held = {table: bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one() for table in TABLES}
    if any(held.values()):
        raise RuntimeError(f"Refusing to downgrade 0038: {held} rows would be lost.")
    op.drop_index("ix_job_share_views_link_id", table_name="job_share_views")
    op.drop_table("job_share_views")
    op.drop_index("ix_job_share_links_job_id", table_name="job_share_links")
    op.drop_table("job_share_links")
    op.drop_index("ix_job_location_points_job_id_recorded_at", table_name="job_location_points")
    op.drop_table("job_location_points")
