"""Console list (CR-B5 / E-90c) - review moderation.

- `review_moderation`: one row per moderated rating (visible / hidden, reason code, note, who, when).

Downgrade is refused while any row exists, and always offline.

Revision ID: 0049_t_review_moderation
Revises: 0048_t_regular_read_model
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0049_t_review_moderation"
down_revision: Union[str, None] = "0048_t_regular_read_model"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "review_moderation",
        sa.Column("rating_id", sa.String(64), sa.ForeignKey("job_ratings.id", ondelete="RESTRICT",
                                                             name=op.f("fk_review_moderation_rating_id_job_ratings")),
                  primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('visible', 'hidden')", name=op.f("ck_review_moderation_state_valid")),
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0049 is refused: its data cannot be checked offline.")
    rows = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM review_moderation")).scalar_one()
    if rows:
        raise RuntimeError(f"Refusing to downgrade 0049: rows would be lost: {{'review_moderation': {rows}}}.")
    op.drop_table("review_moderation")
