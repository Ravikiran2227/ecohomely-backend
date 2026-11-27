"""Handover v1.32 10P item 3 (department 14; NEW / RECONSTRUCTED, CR-T83, CR-T84) - chat oversight grants and chat
moderation decisions. The chat messages themselves stay in Firestore; nothing of them is stored here.

- `chat_oversight_grants`: one staff member, one job, inside one support ticket; expires after at most 2 h.
- `chat_moderation_decisions`: block / no action on a conduct or safety report (one per ticket); a block is lifted by a
  different person than the one who blocked.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0059_t_d14_chat_oversight
Revises: 0058_t_d13_calendar_leads
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0059_t_d14_chat_oversight"
down_revision: Union[str, None] = "0058_t_d13_calendar_leads"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("chat_oversight_grants", "chat_moderation_decisions")


def upgrade() -> None:
    op.create_table(
        "chat_oversight_grants",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey(
            "support_tickets.id", ondelete="RESTRICT", name=op.f("fk_chat_oversight_grants_ticket")), nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_chat_oversight_grants_job")), nullable=False),
        sa.Column("staff_id", sa.String(64), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("ended_at", TZ, nullable=True),
        sa.Column("ended_by", sa.String(64), nullable=True),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_chat_oversight_grants_expires_after_start")),
        sa.CheckConstraint("(ended_at IS NULL) = (ended_by IS NULL)", name=op.f("ck_chat_oversight_grants_end_recorded")),
    )
    op.create_index("ix_chat_oversight_grants_job_staff", "chat_oversight_grants", ["job_id", "staff_id"])
    ck = "ck_chat_moderation_decisions_"
    op.create_table(
        "chat_moderation_decisions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey(
            "support_tickets.id", ondelete="RESTRICT", name=op.f("fk_chat_moderation_decisions_ticket")),
            nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_chat_moderation_decisions_job")), nullable=False),
        sa.Column("decision", sa.String(12), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=False),
        sa.Column("decided_at", TZ, nullable=False),
        sa.Column("lifted_at", TZ, nullable=True),
        sa.Column("lifted_by", sa.String(64), nullable=True),
        sa.Column("lift_reason", sa.String(64), nullable=True),
        sa.UniqueConstraint("ticket_id", name=op.f("uq_chat_moderation_decisions_ticket")),
        sa.CheckConstraint("decision IN ('block', 'no_action')", name=op.f(ck + "decision_valid")),
        sa.CheckConstraint("lifted_at IS NULL OR decision = 'block'", name=op.f(ck + "only_blocks_lift")),
        sa.CheckConstraint("(lifted_at IS NULL) = (lifted_by IS NULL) AND (lifted_at IS NULL) = (lift_reason IS NULL)",
                           name=op.f(ck + "lift_recorded")),
        sa.CheckConstraint("lifted_by IS NULL OR lifted_by <> decided_by", name=op.f(ck + "lift_by_another")),
    )
    op.create_index("ix_chat_moderation_decisions_job", "chat_moderation_decisions", ["job_id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0059 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0059: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
