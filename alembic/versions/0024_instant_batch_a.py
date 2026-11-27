"""Instant Cycle 2 — Migration Batch A (Owner-approved). Additive only.

Covers `docs/instant_api_contract_v1.md` Cycle 2 §1 (job status v2),
§2 (payments), §3 (cancellations) and §8 (price frozen on the job). Not in
this batch: OTP (§4), device tokens (§5), onboarding/KYC (§6), worker base
location (§7), extra work (§9), the auto-territory event (§10) and the
worker payout column of §8 (no Owner payout rule; no payouts).

- `jobs.status`: + `payment_pending`, `cancelled`, `no_show`.
- `jobs`: frozen price (`price_book_version`, `price_status`,
  `subtotal_minor`, `gst_rate_bps`, `gst_minor`, `total_minor`,
  `price_currency`; all or none, total = subtotal + gst) and cancellation
  (`cancellation_policy_version`, `cancel_free_until`, `cancelled_at`,
  `cancellation_reason`, `cancelled_by_type`, `cancellation_fee_minor`,
  `no_show_at`). Every existing job keeps NULLs: nothing is back-filled.
- `job_events`: event types + `payment_pending`, `payment_captured`,
  `cancelled`, `no_show`; from/to statuses + the three new statuses.
- New tables `payments`, `payment_attempts` (append-only, like the 0023
  audit tables), `refunds`, `payment_webhook_events`.

SQLite note: changing `job_events`' CHECK constraints rebuilds the table,
which drops its 0023 append-only triggers; they are re-created here.

Downgrade is refused while any payment-era data exists (payments, refunds,
webhook events, jobs in a new status or with a frozen price / cancellation
data, or events of a new type): dropping them would lose money records. An
offline downgrade can't check, so it is refused.

Revision ID: 0024_instant_batch_a
Revises: 0023_append_only_audit
Create Date: 2026-11-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0024_instant_batch_a"
down_revision: Union[str, None] = "0023_append_only_audit"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
JOB_STATUSES_0023 = (
    "requested", "validated", "ready_for_dispatch", "offered", "assigned",
    "accepted", "en_route", "arrived", "scope_confirmed", "in_progress",
    "checklist_completed", "evidence_submitted", "customer_confirmation",
    "quality_review", "re_clean_required", "quality_passed", "completed",
)
NEW_JOB_STATUSES = ("payment_pending", "cancelled", "no_show")
JOB_STATUSES_0024 = (NEW_JOB_STATUSES[0], *JOB_STATUSES_0023, *NEW_JOB_STATUSES[1:])
EVENTS_0023 = (
    "requested", "validated", "dispatch_ready", "offered", "accepted", "journey_started", "arrived",
    "scope_confirmed", "started", "checklist_completed", "evidence_submitted", "customer_confirmed",
    "quality_review_started", "quality_passed", "quality_failed", "offer_rejected", "customer_declined",
    "dispatch_reopened", "re_clean_created", "re_clean_failed", "re_clean_resolved",
)
NEW_EVENTS = ("payment_pending", "payment_captured", "cancelled", "no_show")
EVENTS_0024 = (*EVENTS_0023, *NEW_EVENTS)
PAYMENT_STATUSES = ("created", "captured", "partially_refunded", "refunded", "cancelled")
ATTEMPT_SOURCES = ("client", "webhook", "reconciliation")
ATTEMPT_OUTCOMES = ("captured", "duplicate", "failed", "signature_invalid", "amount_mismatch", "payment_mismatch",
                    "late_capture", "capture_pending")
REFUND_STATUSES = ("pending", "processed", "failed")
REFUND_REASONS = ("cancellation", "late_capture", "service_issue", "duplicate_payment", "goodwill", "other")
REQUESTER_TYPES = ("customer", "operations", "system")

PRICE_COLUMNS = ("price_book_version", "price_status", "subtotal_minor", "gst_rate_bps", "gst_minor", "total_minor",
                 "price_currency")
CANCELLATION_COLUMNS = ("cancellation_policy_version", "cancel_free_until", "cancelled_at", "cancellation_reason",
                        "cancelled_by_type", "cancellation_fee_minor", "no_show_at")
JOB_CHECKS = {
    "price_fields_complete": " AND ".join(f"(price_book_version IS NULL) = ({c} IS NULL)" for c in PRICE_COLUMNS[1:]),
    "price_total_consistent": "total_minor IS NULL OR (subtotal_minor >= 0 AND gst_minor >= 0 AND "
                              "total_minor = subtotal_minor + gst_minor)",
    "price_gst_rate_valid": "gst_rate_bps IS NULL OR (gst_rate_bps >= 0 AND gst_rate_bps <= 10000)",
    "price_status_valid": "price_status IS NULL OR price_status IN ('provisional', 'final')",
    "cancellation_recorded": "(status = 'cancelled') = (cancelled_at IS NOT NULL)",
    "cancellation_complete": "(cancelled_at IS NULL) = (cancellation_reason IS NULL) AND "
                             "(cancelled_at IS NULL) = (cancelled_by_type IS NULL)",
    "cancelled_by_type_valid": "cancelled_by_type IS NULL OR cancelled_by_type IN ('customer', 'operations', 'system')",
    "cancellation_fee_non_negative": "cancellation_fee_minor IS NULL OR cancellation_fee_minor >= 0",
    "cancellation_policy_complete": "(cancellation_policy_version IS NULL) = (cancel_free_until IS NULL)",
    "no_show_recorded": "(status = 'no_show') = (no_show_at IS NOT NULL)",
}
PG_FUNCTION = "ecohomely_refuse_audit_change"  # created by 0023
APPEND_ONLY_0023 = "job_events"  # the 0023 table whose SQLite triggers a rebuild drops


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _set_job_event_checks(events: tuple[str, ...], statuses: tuple[str, ...]) -> None:
    with op.batch_alter_table("job_events") as batch:
        batch.drop_constraint(op.f("ck_job_events_type_valid"), type_="check")
        batch.drop_constraint(op.f("ck_job_events_from_status_valid"), type_="check")
        batch.drop_constraint(op.f("ck_job_events_to_status_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_job_events_type_valid"), _in("event_type", events))
        batch.create_check_constraint(op.f("ck_job_events_from_status_valid"),
                                      f"from_status IS NULL OR {_in('from_status', statuses)}")
        batch.create_check_constraint(op.f("ck_job_events_to_status_valid"),
                                      f"to_status IS NULL OR {_in('to_status', statuses)}")
    if not _is_postgresql():
        _sqlite_append_only(APPEND_ONLY_0023)


def _sqlite_append_only(table: str) -> None:
    """The 0023 SQLite triggers (idempotent)."""
    for action in ("UPDATE", "DELETE"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_{action.lower()}")
        op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                   f"BEGIN SELECT RAISE(ABORT, '{table} is append-only: {action} is not allowed'); END")


def _append_only(table: str) -> None:
    if _is_postgresql():
        op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        _sqlite_append_only(table)


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint(op.f("ck_jobs_status_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_jobs_status_valid"), _in("status", JOB_STATUSES_0024))
        batch.add_column(sa.Column("price_book_version", sa.String(32), nullable=True))
        batch.add_column(sa.Column("price_status", sa.String(16), nullable=True))
        batch.add_column(sa.Column("subtotal_minor", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("gst_rate_bps", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("gst_minor", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("total_minor", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("price_currency", sa.String(3), nullable=True))
        batch.add_column(sa.Column("cancellation_policy_version", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("cancel_free_until", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("cancellation_reason", sa.String(50), nullable=True))
        batch.add_column(sa.Column("cancelled_by_type", sa.String(32), nullable=True))
        batch.add_column(sa.Column("cancellation_fee_minor", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("no_show_at", sa.DateTime(timezone=True), nullable=True))
        for name, condition in JOB_CHECKS.items():
            batch.create_check_constraint(op.f(f"ck_jobs_{name}"), condition)
    _set_job_event_checks(EVENTS_0024, JOB_STATUSES_0024)

    op.create_table(
        "payments",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_order_id", sa.String(64), nullable=False),
        sa.Column("receipt", sa.String(64), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("provider_payment_id", sa.String(64), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refunded_minor", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_in("status", PAYMENT_STATUSES), name=op.f("ck_payments_status_valid")),
        sa.CheckConstraint("provider IN ('mock', 'razorpay')", name=op.f("ck_payments_provider_valid")),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_payments_amount_positive")),
        sa.CheckConstraint("refunded_minor >= 0 AND refunded_minor <= amount_minor",
                           name=op.f("ck_payments_refunded_within_amount")),
        sa.CheckConstraint("(status IN ('captured', 'partially_refunded', 'refunded')) = "
                           "(provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                           name=op.f("ck_payments_capture_recorded")),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_payments_job_id_jobs"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payments")),
        sa.UniqueConstraint("job_id", name=op.f("uq_payments_job_id")),
        sa.UniqueConstraint("provider_order_id", name=op.f("uq_payments_provider_order_id")),
        sa.UniqueConstraint("receipt", name=op.f("uq_payments_receipt")),
        sa.UniqueConstraint("provider_payment_id", name=op.f("uq_payments_provider_payment_id")),
    )
    op.create_table(
        "payment_attempts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("payment_id", sa.String(64), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("provider_payment_id", sa.String(64), nullable=True),
        sa.Column("signature_verified", sa.Boolean(), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_in("source", ATTEMPT_SOURCES), name=op.f("ck_payment_attempts_source_valid")),
        sa.CheckConstraint(_in("outcome", ATTEMPT_OUTCOMES), name=op.f("ck_payment_attempts_outcome_valid")),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], name=op.f("fk_payment_attempts_payment_id_payments"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_attempts")),
    )
    op.create_index("ix_payment_attempts_payment_id_id", "payment_attempts", ["payment_id", "id"])
    _append_only("payment_attempts")
    op.create_table(
        "refunds",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("payment_id", sa.String(64), nullable=False),
        sa.Column("provider_refund_id", sa.String(64), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(50), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("requested_by_type", sa.String(16), nullable=False),
        sa.Column("requested_by_id", sa.String(64), nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_in("status", REFUND_STATUSES), name=op.f("ck_refunds_status_valid")),
        sa.CheckConstraint(_in("reason", REFUND_REASONS), name=op.f("ck_refunds_reason_valid")),
        sa.CheckConstraint(_in("requested_by_type", REQUESTER_TYPES), name=op.f("ck_refunds_requested_by_type_valid")),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_refunds_amount_positive")),
        sa.CheckConstraint("requested_by_type = 'system' OR requested_by_id IS NOT NULL",
                           name=op.f("ck_refunds_requester_identified")),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"], name=op.f("fk_refunds_payment_id_payments"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_refunds")),
        sa.UniqueConstraint("provider_refund_id", name=op.f("uq_refunds_provider_refund_id")),
    )
    op.create_index("ix_refunds_payment_id_created_at", "refunds", ["payment_id", "created_at"])
    op.create_index("uq_refunds_payment_id_idempotency_key", "refunds", ["payment_id", "idempotency_key"],
                    unique=True)
    op.create_table(
        "payment_webhook_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_event_id", sa.String(128), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("provider IN ('mock', 'razorpay')", name=op.f("ck_payment_webhook_events_provider_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_webhook_events")),
        sa.UniqueConstraint("provider_event_id", name=op.f("uq_payment_webhook_events_provider_event_id")),
    )


def _refuse_if_batch_a_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0024 is refused: payment and cancellation data cannot be checked "
                           "offline.")
    bind = op.get_bind()
    price_or_cancel = " OR ".join(f"{c} IS NOT NULL" for c in (*PRICE_COLUMNS, *CANCELLATION_COLUMNS))
    counts = {
        "payment(s)": "SELECT COUNT(*) FROM payments",
        "payment attempt(s)": "SELECT COUNT(*) FROM payment_attempts",
        "refund(s)": "SELECT COUNT(*) FROM refunds",
        "payment webhook event(s)": "SELECT COUNT(*) FROM payment_webhook_events",
        "job(s) in a Batch A status": f"SELECT COUNT(*) FROM jobs WHERE {_in('status', NEW_JOB_STATUSES)}",
        "job(s) with a frozen price or cancellation data": f"SELECT COUNT(*) FROM jobs WHERE {price_or_cancel}",
        "job event(s) of a Batch A type": f"SELECT COUNT(*) FROM job_events WHERE {_in('event_type', NEW_EVENTS)}",
    }
    found = {name: n for name, sql in counts.items() if (n := bind.execute(sa.text(sql)).scalar_one())}
    if found:
        listed = ", ".join(f"{n} {name}" for name, n in found.items())
        raise RuntimeError(f"Refusing to downgrade 0024: {listed} exist and cannot be stored under 0023 (money "
                           f"records would be lost).")


def downgrade() -> None:
    _refuse_if_batch_a_data()  # first: a refusal changes nothing
    op.drop_table("payment_webhook_events")
    op.drop_index("uq_refunds_payment_id_idempotency_key", table_name="refunds")
    op.drop_index("ix_refunds_payment_id_created_at", table_name="refunds")
    op.drop_table("refunds")
    if _is_postgresql():
        op.execute("DROP TRIGGER IF EXISTS trg_payment_attempts_no_truncate ON payment_attempts")
        op.execute("DROP TRIGGER IF EXISTS trg_payment_attempts_append_only ON payment_attempts")
    op.drop_index("ix_payment_attempts_payment_id_id", table_name="payment_attempts")
    op.drop_table("payment_attempts")
    op.drop_table("payments")
    _set_job_event_checks(EVENTS_0023, JOB_STATUSES_0023)
    with op.batch_alter_table("jobs") as batch:
        for name in JOB_CHECKS:
            batch.drop_constraint(op.f(f"ck_jobs_{name}"), type_="check")
        for column in reversed((*PRICE_COLUMNS, *CANCELLATION_COLUMNS)):
            batch.drop_column(column)
        batch.drop_constraint(op.f("ck_jobs_status_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_jobs_status_valid"), _in("status", JOB_STATUSES_0023))
