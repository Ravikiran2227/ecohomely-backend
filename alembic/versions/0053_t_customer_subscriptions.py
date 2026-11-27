"""Stage 3 CUS-SUB-001 (contract section 16.1, E-380, C7) - AMC / customer subscriptions, pay per visit.

- `customer_subscriptions`: the plan, the address, the preferred weekday and window, active / paused (until a date) /
  cancelled (reason); one live subscription per customer, plan and address (409 `subscription_exists`); no amount.
- `customer_subscription_visits`: one row per visit number: `created` with its (normal, scheduled Instant) job, or
  `skipped` with the reason.

Downgrade is refused while any row exists, and always offline.

Revision ID: 0053_t_customer_subscriptions
Revises: 0052_t_regular_payments
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0053_t_customer_subscriptions"
down_revision: Union[str, None] = "0052_t_regular_payments"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("customer_subscriptions", "customer_subscription_visits")
CK = "ck_customer_subscriptions_"


def upgrade() -> None:
    op.create_table(
        "customer_subscriptions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("customer_id", sa.String(64),
                  sa.ForeignKey("customers.id", ondelete="RESTRICT",
                                name=op.f("fk_customer_subscriptions_customer_id_customers")), nullable=False),
        sa.Column("plan_code", sa.String(64), nullable=False),
        sa.Column("service_id", sa.String(100), nullable=False),
        sa.Column("package_id", sa.String(100), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("visits_per_period", sa.Integer(), nullable=False),
        sa.Column("period", sa.String(16), nullable=False),
        sa.Column("interval_days", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(300), nullable=False),
        sa.Column("area", sa.String(100), nullable=False),
        sa.Column("instructions", sa.String(1000), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("address_key", sa.String(64), nullable=False),
        sa.Column("preferred_weekday", sa.Integer(), nullable=False),
        sa.Column("preferred_window", sa.String(16), nullable=False),
        sa.Column("first_visit_on", sa.Date(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("paused_until", sa.Date(), nullable=True),
        sa.Column("visits_done", sa.Integer(), nullable=False),
        sa.Column("next_visit_at", TZ, nullable=False),
        sa.Column("cancel_reason", sa.String(32), nullable=True),
        sa.Column("cancelled_at", TZ, nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("status IN ('active', 'paused', 'cancelled')", name=op.f(CK + "status_valid")),
        sa.CheckConstraint("period IN ('monthly', 'quarterly')", name=op.f(CK + "period_valid")),
        sa.CheckConstraint("preferred_window IN ('morning', 'afternoon', 'evening')", name=op.f(CK + "window_valid")),
        sa.CheckConstraint("preferred_weekday BETWEEN 0 AND 6", name=op.f(CK + "weekday_valid")),
        sa.CheckConstraint("visits_per_period BETWEEN 1 AND 4 AND quantity >= 1", name=op.f(CK + "counts_valid")),
        sa.CheckConstraint("visits_done >= 0", name=op.f(CK + "visits_done_valid")),
        sa.CheckConstraint("(status = 'paused') = (paused_until IS NOT NULL)", name=op.f(CK + "paused_has_until")),
        sa.CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)",
                           name=op.f(CK + "cancelled_has_reason")),
        sa.CheckConstraint("cancel_reason IS NULL OR cancel_reason IN ('no_longer_needed', 'moving', 'price', "
                           "'quality', 'schedule', 'other')", name=op.f(CK + "cancel_reason_valid")),
    )
    op.create_index("uq_customer_subscriptions_live", "customer_subscriptions",
                    ["customer_id", "plan_code", "address_key"], unique=True,
                    postgresql_where=sa.text("status <> 'cancelled'"), sqlite_where=sa.text("status <> 'cancelled'"))
    op.create_index("ix_customer_subscriptions_due", "customer_subscriptions", ["status", "next_visit_at"])
    op.create_index("ix_customer_subscriptions_customer", "customer_subscriptions", ["customer_id", "created_at"])
    op.create_table(
        "customer_subscription_visits",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("subscription_id", sa.String(64),
                  sa.ForeignKey("customer_subscriptions.id", ondelete="RESTRICT",
                                name=op.f("fk_customer_subscription_visits_subscription")), nullable=False),
        sa.Column("visit_number", sa.Integer(), nullable=False),
        sa.Column("scheduled_at", TZ, nullable=False),
        sa.Column("outcome", sa.String(8), nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey("jobs.id", ondelete="RESTRICT",
                                                         name=op.f("fk_customer_subscription_visits_job")),
                  nullable=True),
        sa.Column("skip_reason", sa.String(64), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.UniqueConstraint("subscription_id", "visit_number", name=op.f("uq_customer_subscription_visits_number")),
        sa.UniqueConstraint("job_id", name=op.f("uq_customer_subscription_visits_job_id")),
        sa.CheckConstraint("outcome IN ('created', 'skipped')",
                           name=op.f("ck_customer_subscription_visits_outcome_valid")),
        sa.CheckConstraint("(outcome = 'created') = (job_id IS NOT NULL)",
                           name=op.f("ck_customer_subscription_visits_created_has_job")),
        sa.CheckConstraint("(outcome = 'skipped') = (skip_reason IS NOT NULL)",
                           name=op.f("ck_customer_subscription_visits_skipped_has_reason")),
        sa.CheckConstraint("visit_number >= 1", name=op.f("ck_customer_subscription_visits_number_valid")),
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0053 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0053: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
