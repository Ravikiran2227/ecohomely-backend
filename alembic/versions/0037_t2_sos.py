"""T2-M5 - SOS alerts and notes (contract S14). Additive only.

- `sos_alerts` (new): one row per SOS (customer or assigned partner) on a job; open -> acknowledged -> closed, with the
  escalation time and a `rate_limited` flag for bursts that are still recorded.
- `sos_notes` (new): staff notes on an SOS.

Downgrade is refused while either table has a row (safety records would be lost) and always offline.

Revision ID: 0037_t2_sos
Revises: 0036_t2_earnings_payouts
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0037_t2_sos"
down_revision: Union[str, None] = "0036_t2_earnings_payouts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ALERTS = "sos_alerts"
NOTES = "sos_notes"


def upgrade() -> None:
    op.create_table(
        ALERTS,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey("jobs.id", ondelete="RESTRICT",
                                                         name=op.f("fk_sos_alerts_job_id_jobs")), nullable=False),
        sa.Column("reporter_type", sa.String(16), nullable=False),
        sa.Column("reporter_id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=True),
        sa.Column("latitude", sa.Double(), nullable=True),
        sa.Column("longitude", sa.Double(), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("rate_limited", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledged_by", sa.String(128), nullable=True),
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by", sa.String(128), nullable=True),
        sa.Column("close_reason", sa.String(500), nullable=True),
        sa.CheckConstraint("status IN ('open', 'acknowledged', 'closed')", name=op.f("ck_sos_alerts_status_valid")),
        sa.CheckConstraint("reporter_type IN ('customer', 'worker')", name=op.f("ck_sos_alerts_reporter_type_valid")),
        sa.CheckConstraint("status <> 'acknowledged' OR acknowledged_at IS NOT NULL",
                           name=op.f("ck_sos_alerts_acknowledged_recorded")),
        sa.CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name=op.f("ck_sos_alerts_closed_recorded")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sos_alerts")),
    )
    op.create_index("ix_sos_alerts_job_status", ALERTS, ["job_id", "status"])
    op.create_index("ix_sos_alerts_status_created", ALERTS, ["status", "created_at"])
    op.create_index("ix_sos_alerts_reporter", ALERTS, ["reporter_type", "reporter_id", "created_at"])
    op.create_table(
        NOTES,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sos_id", sa.Integer(), sa.ForeignKey("sos_alerts.id", ondelete="RESTRICT",
                                                        name=op.f("fk_sos_notes_sos_id_sos_alerts")), nullable=False),
        sa.Column("author", sa.String(128), nullable=False),
        sa.Column("body", sa.String(2000), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(trim(body)) > 0", name=op.f("ck_sos_notes_body_not_blank")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sos_notes")),
    )
    op.create_index("ix_sos_notes_sos", NOTES, ["sos_id", "id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0037 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    found = {name: bind.execute(sa.text(f"SELECT COUNT(*) FROM {name}")).scalar_one() for name in (ALERTS, NOTES)}
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0037: " + ", ".join(f"{v} rows in {k}" for k, v in found.items())
                           + " would be lost (SOS records).")
    op.drop_index("ix_sos_notes_sos", table_name=NOTES)
    op.drop_table(NOTES)
    op.drop_index("ix_sos_alerts_reporter", table_name=ALERTS)
    op.drop_index("ix_sos_alerts_status_created", table_name=ALERTS)
    op.drop_index("ix_sos_alerts_job_status", table_name=ALERTS)
    op.drop_table(ALERTS)
