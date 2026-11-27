"""Marketing step 3 (handover 10N, contract 17.1, GRW-SEG-001, GRW-CMP-001) - segments and campaigns.

- `marketing_segments`: a name and a rule set only (members are computed, never stored).
- `marketing_campaigns`: push / SMS, purpose `marketing`, proposed by MK, approved by a different person before any
  send (DB checks), stoppable.
- `campaign_recipients`: one result per campaign and customer (sent / suppressed with reason / failed); no phone, no
  text.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0056_t_marketing_campaigns
Revises: 0055_t_agency_register
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0056_t_marketing_campaigns"
down_revision: Union[str, None] = "0055_t_agency_register"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("marketing_segments", "marketing_campaigns", "campaign_recipients")
CK = "ck_marketing_campaigns_"


def upgrade() -> None:
    op.create_table(
        "marketing_segments",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
    )
    op.create_table(
        "marketing_campaigns",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("segment_id", sa.String(40), sa.ForeignKey(
            "marketing_segments.id", ondelete="RESTRICT",
            name=op.f("fk_marketing_campaigns_segment_id_marketing_segments")), nullable=False),
        sa.Column("channel", sa.String(8), nullable=False),
        sa.Column("template_id", sa.String(64), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("schedule_at", TZ, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("audience_estimate", sa.Integer(), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision_reason", sa.String(64), nullable=True),
        sa.Column("stopped_by", sa.String(64), nullable=True),
        sa.Column("stopped_at", TZ, nullable=True),
        sa.Column("stop_reason", sa.String(64), nullable=True),
        sa.Column("completed_at", TZ, nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("status IN ('proposed', 'scheduled', 'rejected', 'sending', 'completed', 'stopped')",
                           name=op.f(CK + "status_valid")),
        sa.CheckConstraint("channel IN ('push', 'sms')", name=op.f(CK + "channel_valid")),
        sa.CheckConstraint("purpose = 'marketing'", name=op.f(CK + "purpose_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by", name=op.f(CK + "two_different_people")),
        sa.CheckConstraint("status NOT IN ('scheduled', 'sending', 'completed') OR decided_by IS NOT NULL",
                           name=op.f(CK + "approved_before_sending")),
    )
    op.create_index("ix_marketing_campaigns_status_schedule", "marketing_campaigns", ["status", "schedule_at"])
    op.create_table(
        "campaign_recipients",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("campaign_id", sa.String(40), sa.ForeignKey(
            "marketing_campaigns.id", ondelete="RESTRICT", name=op.f("fk_campaign_recipients_campaign")),
            nullable=False),
        sa.Column("customer_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.UniqueConstraint("campaign_id", "customer_id", name=op.f("uq_campaign_recipients_campaign_customer")),
        sa.CheckConstraint("status IN ('sent', 'suppressed', 'failed')",
                           name=op.f("ck_campaign_recipients_status_valid")),
        sa.CheckConstraint("(status = 'sent') = (reason IS NULL)",
                           name=op.f("ck_campaign_recipients_reason_iff_not_sent")),
    )
    op.create_index("ix_campaign_recipients_customer_sent", "campaign_recipients",
                    ["customer_id", "status", "created_at"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0056 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0056: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
