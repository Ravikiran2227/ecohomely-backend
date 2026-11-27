"""T2-M4 - worker earnings ledger and weekly payouts (contract S15). Additive only.

- `earning_entries` (new): one `job_fee` credit per completed job (unique job + kind) at the versioned PROVISIONAL test
  fee table; append-only (PostgreSQL: UPDATE, DELETE and TRUNCATE refused; SQLite: UPDATE and DELETE refused).
- `payout_holds`, `payout_week_closures`, `payout_batches`, `payout_lines` (new): week close (Sunday 23:59 IST,
  minimum carried forward, holds), two-person batches (proposer <> decider; one live batch per week).

Completed jobs that exist already are NOT credited by the migration: `python -m app.payouts.ops credit-completed` does
that, idempotently, when payouts are switched on.

Downgrade is refused while any of the tables has a row (money records would be lost) and always offline.

Revision ID: 0036_t2_earnings_payouts
Revises: 0035_t_onboarding_gates
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0036_t2_earnings_payouts"
down_revision: Union[str, None] = "0035_t_onboarding_gates"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ENTRIES = "earning_entries"
HOLDS = "payout_holds"
CLOSURES = "payout_week_closures"
BATCHES = "payout_batches"
LINES = "payout_lines"
TABLES = (LINES, BATCHES, CLOSURES, HOLDS, ENTRIES)  # drop order
PG_FUNCTION = "earning_entries_append_only"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _fk(column: str, target: str, table: str) -> sa.ForeignKey:
    return sa.ForeignKey(target, ondelete="RESTRICT", name=op.f(f"fk_{table}_{column}_{target.split('.')[0]}"))


def upgrade() -> None:
    op.create_table(
        ENTRIES,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("worker_id", sa.String(64), _fk("worker_id", "workers.id", ENTRIES), nullable=False),
        sa.Column("job_id", sa.String(64), _fk("job_id", "jobs.id", ENTRIES), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("fee_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("fee_table_version", sa.String(32), nullable=False),
        sa.Column("fee_status", sa.String(16), nullable=False),
        sa.Column("model", sa.String(16), nullable=False),
        sa.Column("service_category", sa.String(100), nullable=False),
        sa.Column("package_id", sa.String(100), nullable=True),
        sa.Column("week", sa.String(8), nullable=False),
        sa.Column("earned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("kind", ("job_fee",)), name=op.f("ck_earning_entries_kind_valid")),
        sa.CheckConstraint(_in("fee_status", ("provisional", "final")), name=op.f("ck_earning_entries_fee_status_valid")),
        sa.CheckConstraint(_in("model", ("instant", "regular")), name=op.f("ck_earning_entries_model_valid")),
        sa.CheckConstraint("fee_minor > 0", name=op.f("ck_earning_entries_fee_positive")),
        sa.CheckConstraint("length(week) = 8", name=op.f("ck_earning_entries_week_format")),
        sa.UniqueConstraint("job_id", "kind", name="uq_earning_entries_job_kind"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_earning_entries")),
    )
    op.create_index("ix_earning_entries_worker_week", ENTRIES, ["worker_id", "week", "id"])
    op.create_index("ix_earning_entries_week", ENTRIES, ["week", "id"])
    if _is_postgresql():
        op.execute(f"CREATE OR REPLACE FUNCTION {PG_FUNCTION}() RETURNS trigger AS $$ BEGIN "
                   f"RAISE EXCEPTION '{ENTRIES} is append-only: % is not allowed', TG_OP; END; $$ LANGUAGE plpgsql")
        op.execute(f"CREATE TRIGGER trg_{ENTRIES}_append_only BEFORE UPDATE OR DELETE ON {ENTRIES} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{ENTRIES}_no_truncate BEFORE TRUNCATE ON {ENTRIES} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{ENTRIES}_no_{action.lower()} BEFORE {action} ON {ENTRIES} "
                       f"BEGIN SELECT RAISE(ABORT, '{ENTRIES} is append-only: {action} is not allowed'); END")

    op.create_table(
        HOLDS,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("worker_id", sa.String(64), _fk("worker_id", "workers.id", HOLDS), nullable=False),
        sa.Column("reason", sa.String(100), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hold_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_by", sa.String(128), nullable=False),
        sa.CheckConstraint("hold_until > starts_at", name=op.f("ck_payout_holds_ends_after_start")),
        sa.CheckConstraint("length(trim(reason)) > 0", name=op.f("ck_payout_holds_reason_not_blank")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payout_holds")),
    )
    op.create_index("ix_payout_holds_worker", HOLDS, ["worker_id", "hold_until"])

    op.create_table(
        CLOSURES,
        sa.Column("week", sa.String(8), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_by", sa.String(128), nullable=False),
        sa.Column("minimum_minor", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("length(week) = 8", name=op.f("ck_payout_week_closures_week_format")),
        sa.PrimaryKeyConstraint("week", name=op.f("pk_payout_week_closures")),
    )

    op.create_table(
        BATCHES,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("week", sa.String(8), _fk("week", "payout_week_closures.week", BATCHES), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("total_minor", sa.BigInteger(), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason_code", sa.String(500), nullable=True),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.Column("paid_by", sa.String(64), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_in("state", ("pending", "approved", "rejected", "paid")),
                           name=op.f("ck_payout_batches_state_valid")),
        sa.CheckConstraint("total_minor > 0 AND line_count > 0", name=op.f("ck_payout_batches_not_empty")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by",
                           name=op.f("ck_payout_batches_two_different_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_by IS NULL)",
                           name=op.f("ck_payout_batches_decided_iff_not_pending")),
        sa.CheckConstraint("(state = 'paid') = (paid_at IS NOT NULL)", name=op.f("ck_payout_batches_paid_iff_paid_at")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payout_batches")),
    )
    op.create_index("uq_payout_batches_live_week", BATCHES, ["week"], unique=True,
                    postgresql_where=sa.text("state <> 'rejected'"), sqlite_where=sa.text("state <> 'rejected'"))

    op.create_table(
        LINES,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("week", sa.String(8), _fk("week", "payout_week_closures.week", LINES), nullable=False),
        sa.Column("worker_id", sa.String(64), _fk("worker_id", "workers.id", LINES), nullable=False),
        sa.Column("earned_minor", sa.BigInteger(), nullable=False),
        sa.Column("carried_in_minor", sa.BigInteger(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("carry_forward_minor", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("carried_to_week", sa.String(8), nullable=True),
        sa.Column("batch_id", sa.Integer(), _fk("batch_id", "payout_batches.id", LINES), nullable=True),
        sa.Column("transfer_reference", sa.String(64), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_in("state", ("payable", "carried", "held", "paid")), name=op.f("ck_payout_lines_state_valid")),
        sa.CheckConstraint("earned_minor >= 0 AND carried_in_minor >= 0 AND amount_minor >= 0 "
                           "AND carry_forward_minor >= 0", name=op.f("ck_payout_lines_not_negative")),
        sa.CheckConstraint("earned_minor + carried_in_minor = amount_minor + carry_forward_minor",
                           name=op.f("ck_payout_lines_sums_match")),
        sa.CheckConstraint("(state IN ('payable', 'paid')) = (amount_minor > 0 AND carry_forward_minor = 0)",
                           name=op.f("ck_payout_lines_payable_or_carried")),
        sa.CheckConstraint("(state = 'paid') = (paid_at IS NOT NULL AND transfer_reference IS NOT NULL)",
                           name=op.f("ck_payout_lines_paid_iff_transferred")),
        sa.UniqueConstraint("week", "worker_id", name="uq_payout_lines_week_worker"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payout_lines")),
    )
    op.create_index("ix_payout_lines_worker", LINES, ["worker_id", "week"])
    op.create_index("ix_payout_lines_batch", LINES, ["batch_id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0036 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    found = {name: bind.execute(sa.text(f"SELECT COUNT(*) FROM {name}")).scalar_one() for name in TABLES}
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0036: " + ", ".join(f"{v} rows in {k}" for k, v in found.items())
                           + " would be lost (earnings and payout records).")
    op.drop_index("ix_payout_lines_batch", table_name=LINES)
    op.drop_index("ix_payout_lines_worker", table_name=LINES)
    op.drop_table(LINES)
    op.drop_index("uq_payout_batches_live_week", table_name=BATCHES)
    op.drop_table(BATCHES)
    op.drop_table(CLOSURES)
    op.drop_index("ix_payout_holds_worker", table_name=HOLDS)
    op.drop_table(HOLDS)
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{ENTRIES}_no_truncate ON {ENTRIES}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{ENTRIES}_append_only ON {ENTRIES}")
        op.execute(f"DROP FUNCTION IF EXISTS {PG_FUNCTION}()")
    else:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{ENTRIES}_no_{action}")
    op.drop_index("ix_earning_entries_week", table_name=ENTRIES)
    op.drop_index("ix_earning_entries_worker_week", table_name=ENTRIES)
    op.drop_table(ENTRIES)
