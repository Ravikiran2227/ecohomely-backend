"""Handover v1.32 10P item 4 (OS 3.8; NEW / RECONSTRUCTED, CR-T85, CR-T86) - dynamic content.

- `content_items`: banner / offer / announcement in one predefined app slot, targeting (pincodes, services), window,
  priority; draft -> in_review -> published | rejected; published -> deactivated. A DB CHECK keeps the reviewer apart
  from the author and the submitter and requires a reviewer before publishing.
- `content_counters`: impressions and clicks per item and IST day (no viewer data).

Downgrade is refused while any row exists, and always offline.

Revision ID: 0060_t_dynamic_content
Revises: 0059_t_d14_chat_oversight
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0060_t_dynamic_content"
down_revision: Union[str, None] = "0059_t_d14_chat_oversight"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("content_items", "content_counters")


def upgrade() -> None:
    ck = "ck_content_items_"
    op.create_table(
        "content_items",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("content_type", sa.String(16), nullable=False),
        sa.Column("slot", sa.String(48), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("body", sa.String(500), nullable=True),
        sa.Column("image_url", sa.String(500), nullable=True),
        sa.Column("link_url", sa.String(500), nullable=True),
        sa.Column("pincodes", sa.JSON(), nullable=True),
        sa.Column("services", sa.JSON(), nullable=True),
        sa.Column("start_at", TZ, nullable=False),
        sa.Column("end_at", TZ, nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("submitted_by", sa.String(64), nullable=True),
        sa.Column("submitted_at", TZ, nullable=True),
        sa.Column("reviewed_by", sa.String(64), nullable=True),
        sa.Column("reviewed_at", TZ, nullable=True),
        sa.Column("review_reason", sa.String(64), nullable=True),
        sa.Column("deactivated_by", sa.String(64), nullable=True),
        sa.Column("deactivated_at", TZ, nullable=True),
        sa.Column("deactivate_reason", sa.String(64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("status IN ('draft', 'in_review', 'published', 'rejected', 'deactivated')",
                           name=op.f(ck + "status_valid")),
        sa.CheckConstraint("content_type IN ('banner', 'offer', 'announcement')", name=op.f(ck + "type_valid")),
        sa.CheckConstraint("end_at > start_at", name=op.f(ck + "window_valid")),
        sa.CheckConstraint("priority >= 0 AND priority <= 100", name=op.f(ck + "priority_valid")),
        sa.CheckConstraint("reviewed_by IS NULL OR (reviewed_by <> created_by AND reviewed_by <> submitted_by)",
                           name=op.f(ck + "two_different_people")),
        sa.CheckConstraint("status NOT IN ('published', 'deactivated') OR reviewed_by IS NOT NULL",
                           name=op.f(ck + "reviewed_before_publishing")),
        sa.CheckConstraint("version >= 1", name=op.f(ck + "version_valid")),
    )
    op.create_index("ix_content_items_slot_status", "content_items", ["slot", "status", "start_at"])
    op.create_table(
        "content_counters",
        sa.Column("item_id", sa.String(40), sa.ForeignKey(
            "content_items.id", ondelete="RESTRICT", name=op.f("fk_content_counters_item")), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("impressions", sa.BigInteger(), nullable=False),
        sa.Column("clicks", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("impressions >= 0 AND clicks >= 0", name=op.f("ck_content_counters_counts_valid")),
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0060 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0060: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
