"""S1-T5 - reconciliation runs and gaps, KPI snapshots (PROPOSED contract R1 sections 5-6). Additive.

- `reconciliation_runs`: one run per IST business date, scope and generation (a re-run is a new generation).
- `reconciliation_gaps`: the differences found; `explained` needs a reason and a time. Never deleted.
- `kpi_snapshots`: values the daily `kpi_snapshot` task computes; reads never recompute.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0046_t_reconciliation_kpis
Revises: 0045_t_tolet
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0046_t_reconciliation_kpis"
down_revision: Union[str, None] = "0045_t_tolet"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("reconciliation_gaps", "reconciliation_runs", "kpi_snapshots")
GAP_KINDS = ("missing_in_ledger", "missing_at_provider", "amount_mismatch", "status_mismatch", "refund_mismatch",
             "duplicate_capture", "late_capture")


def upgrade() -> None:
    op.create_table(
        "reconciliation_runs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("business_date", sa.String(10), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("provider_rows", sa.Integer(), nullable=False),
        sa.Column("ledger_rows", sa.Integer(), nullable=False),
        sa.Column("matched", sa.Integer(), nullable=False),
        sa.Column("gaps", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.CheckConstraint("scope IN ('instant', 'tolet', 'subscription', 'all')",
                           name=op.f("ck_reconciliation_runs_scope_valid")),
        sa.CheckConstraint("generation >= 1", name=op.f("ck_reconciliation_runs_generation_valid")),
        sa.UniqueConstraint("seq", name=op.f("uq_reconciliation_runs_seq")),
        sa.UniqueConstraint("business_date", "scope", "generation",
                            name="uq_reconciliation_runs_date_scope_generation"),
    )
    kinds = ", ".join(f"'{k}'" for k in GAP_KINDS)
    op.create_table(
        "reconciliation_gaps",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey(
            "reconciliation_runs.id", ondelete="RESTRICT",
            name=op.f("fk_reconciliation_gaps_run_id_reconciliation_runs")), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("payment_ref", sa.String(64), nullable=True),
        sa.Column("job_or_order_ref", sa.String(128), nullable=True),
        sa.Column("provider_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("ledger_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("explained_by", sa.String(64), nullable=True),
        sa.Column("explained_at", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.CheckConstraint(f"kind IN ({kinds})", name=op.f("ck_reconciliation_gaps_kind_valid")),
        sa.CheckConstraint("status IN ('open', 'explained')", name=op.f("ck_reconciliation_gaps_status_valid")),
        sa.CheckConstraint("(status = 'explained') = (explained_at IS NOT NULL AND reason_code IS NOT NULL)",
                           name=op.f("ck_reconciliation_gaps_explained_has_reason")),
    )
    op.create_index("ix_reconciliation_gaps_run_status", "reconciliation_gaps", ["run_id", "status"])
    op.create_table(
        "kpi_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("kpi_code", sa.String(64), nullable=False),
        sa.Column("department", sa.String(4), nullable=False),
        sa.Column("period", sa.String(16), nullable=False),
        sa.Column("period_start", TZ, nullable=False),
        sa.Column("period_end", TZ, nullable=False),
        sa.Column("pincode", sa.String(6), nullable=True),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("numerator", sa.BigInteger(), nullable=True),
        sa.Column("denominator", sa.BigInteger(), nullable=True),
        sa.Column("unit", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("not_available_reason", sa.String(32), nullable=True),
        sa.Column("definition_version", sa.String(16), nullable=False),
        sa.Column("computed_at", TZ, nullable=False),
        sa.CheckConstraint("status IN ('ok', 'not_available')", name=op.f("ck_kpi_snapshots_status_valid")),
    )
    op.create_index("ix_kpi_snapshots_code_period", "kpi_snapshots", ["kpi_code", "period_start"])


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0046 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    for table in TABLES:
        count = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
        if count:
            raise RuntimeError(f"Refusing to downgrade 0046: {count} row(s) of {table} would be lost.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    op.drop_index("ix_kpi_snapshots_code_period", table_name="kpi_snapshots")
    op.drop_table("kpi_snapshots")
    op.drop_index("ix_reconciliation_gaps_run_status", table_name="reconciliation_gaps")
    op.drop_table("reconciliation_gaps")
    op.drop_table("reconciliation_runs")
