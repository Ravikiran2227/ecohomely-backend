"""Contract 17.2 (GRW-CPN-001; project-head changes C2, C3; NEW / RECONSTRUCTED, CR-T87) - coupons.

- `marketing_coupons`: proposed by MK; `live` only after the offer (head of D8) and the budget (FA) approvals by two
  different people, neither the proposer (DB CHECKs); `spent_minor` never above the budget (CHECK).
- `coupon_redemptions`: one per job (unique), reserved -> redeemed | cancelled (reason required).
- `coupon_attempts`: the customer's validation attempts (SHA-256 of the code only) for the rate limit.
- `jobs.discount_minor` (nullable). On PostgreSQL `ck_jobs_price_split_consistent` is rebuilt so the advance/balance split
  adds up to the total minus the discount, and `ck_jobs_discount_valid` keeps the discount inside (0, total). On SQLite
  the column is added natively without the CHECKs (as 0029; SQLite is the test engine only).

Downgrade is refused while any coupon row or job discount exists, and always offline.

Revision ID: 0061_t_coupons
Revises: 0060_t_dynamic_content
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0061_t_coupons"
down_revision: Union[str, None] = "0060_t_dynamic_content"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("marketing_coupons", "coupon_redemptions", "coupon_attempts")
OLD_SPLIT = ("(advance_minor IS NULL) = (balance_minor IS NULL) AND (advance_minor IS NULL OR "
             "(total_minor IS NOT NULL AND advance_minor >= 0 AND balance_minor >= 0 AND "
             "advance_minor + balance_minor = total_minor))")
NEW_SPLIT = ("(advance_minor IS NULL) = (balance_minor IS NULL) AND (advance_minor IS NULL OR "
             "(total_minor IS NOT NULL AND advance_minor >= 0 AND balance_minor >= 0 AND "
             "advance_minor + balance_minor = total_minor - COALESCE(discount_minor, 0)))")
DISCOUNT = ("discount_minor IS NULL OR (total_minor IS NOT NULL AND advance_minor IS NOT NULL AND "
            "discount_minor > 0 AND discount_minor < total_minor)")


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    ck = "ck_marketing_coupons_"
    op.create_table(
        "marketing_coupons",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("discount_type", sa.String(8), nullable=False),
        sa.Column("value", sa.BigInteger(), nullable=False),
        sa.Column("eligible", sa.JSON(), nullable=False),
        sa.Column("valid_from", TZ, nullable=False),
        sa.Column("valid_to", TZ, nullable=False),
        sa.Column("per_person_limit", sa.Integer(), nullable=False),
        sa.Column("total_budget_minor", sa.BigInteger(), nullable=False),
        sa.Column("min_order_minor", sa.BigInteger(), nullable=False),
        sa.Column("spent_minor", sa.BigInteger(), nullable=False),
        sa.Column("campaign_id", sa.String(40), sa.ForeignKey(
            "marketing_campaigns.id", ondelete="RESTRICT", name=op.f("fk_marketing_coupons_campaign")),
            nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("offer_decided_by", sa.String(64), nullable=True),
        sa.Column("offer_decided_at", TZ, nullable=True),
        sa.Column("budget_decided_by", sa.String(64), nullable=True),
        sa.Column("budget_decided_at", TZ, nullable=True),
        sa.Column("decision_reason", sa.String(64), nullable=True),
        sa.Column("stopped_by", sa.String(64), nullable=True),
        sa.Column("stopped_at", TZ, nullable=True),
        sa.Column("stop_reason", sa.String(64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("code", name=op.f("uq_marketing_coupons_code")),
        sa.CheckConstraint("status IN ('proposed', 'live', 'rejected', 'stopped')", name=op.f(ck + "status_valid")),
        sa.CheckConstraint("discount_type IN ('percent', 'fixed')", name=op.f(ck + "type_valid")),
        sa.CheckConstraint("value > 0 AND (discount_type <> 'percent' OR value <= 100)", name=op.f(ck + "value_valid")),
        sa.CheckConstraint("valid_to > valid_from", name=op.f(ck + "window_valid")),
        sa.CheckConstraint("per_person_limit >= 1", name=op.f(ck + "limit_valid")),
        sa.CheckConstraint("total_budget_minor > 0 AND min_order_minor >= 0", name=op.f(ck + "amounts_valid")),
        sa.CheckConstraint("spent_minor >= 0 AND spent_minor <= total_budget_minor", name=op.f(ck + "within_budget")),
        sa.CheckConstraint("offer_decided_by IS NULL OR offer_decided_by <> proposed_by",
                           name=op.f(ck + "offer_not_proposer")),
        sa.CheckConstraint("budget_decided_by IS NULL OR budget_decided_by <> proposed_by",
                           name=op.f(ck + "budget_not_proposer")),
        sa.CheckConstraint("offer_decided_by IS NULL OR budget_decided_by IS NULL OR "
                           "offer_decided_by <> budget_decided_by", name=op.f(ck + "two_approvers")),
        sa.CheckConstraint("status <> 'live' OR (offer_decided_by IS NOT NULL AND budget_decided_by IS NOT NULL)",
                           name=op.f(ck + "live_needs_both")),
        sa.CheckConstraint("version >= 1", name=op.f(ck + "version_valid")),
    )
    ck = "ck_coupon_redemptions_"
    op.create_table(
        "coupon_redemptions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("coupon_id", sa.String(40), sa.ForeignKey(
            "marketing_coupons.id", ondelete="RESTRICT", name=op.f("fk_coupon_redemptions_coupon")), nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_coupon_redemptions_job")), nullable=False),
        sa.Column("customer_id", sa.String(64), nullable=False),
        sa.Column("discount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("cancel_reason", sa.String(32), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("job_id", name=op.f("uq_coupon_redemptions_job_id")),
        sa.CheckConstraint("status IN ('reserved', 'redeemed', 'cancelled')", name=op.f(ck + "status_valid")),
        sa.CheckConstraint("discount_minor > 0", name=op.f(ck + "discount_positive")),
        sa.CheckConstraint("(status = 'cancelled') = (cancel_reason IS NOT NULL)", name=op.f(ck + "cancel_reason")),
    )
    op.create_index("ix_coupon_redemptions_coupon_customer", "coupon_redemptions",
                    ["coupon_id", "customer_id", "status"])
    op.create_index("ix_coupon_redemptions_status", "coupon_redemptions", ["status"])
    op.create_table(
        "coupon_attempts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("customer_id", sa.String(64), nullable=False),
        sa.Column("code_sha256", sa.String(64), nullable=False),
        sa.Column("valid", sa.Boolean(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
    )
    op.create_index("ix_coupon_attempts_customer_created", "coupon_attempts", ["customer_id", "created_at"])
    op.add_column("jobs", sa.Column("discount_minor", sa.BigInteger(), nullable=True))
    if _is_postgresql():
        op.drop_constraint(op.f("ck_jobs_price_split_consistent"), "jobs", type_="check")
        op.create_check_constraint(op.f("ck_jobs_price_split_consistent"), "jobs", NEW_SPLIT)
        op.create_check_constraint(op.f("ck_jobs_discount_valid"), "jobs", DISCOUNT)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0061 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    rows["jobs with a discount"] = bind.execute(sa.text(
        "SELECT COUNT(*) FROM jobs WHERE discount_minor IS NOT NULL")).scalar_one()
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0061: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    if _is_postgresql():
        op.drop_constraint(op.f("ck_jobs_discount_valid"), "jobs", type_="check")
        op.drop_constraint(op.f("ck_jobs_price_split_consistent"), "jobs", type_="check")
        op.create_check_constraint(op.f("ck_jobs_price_split_consistent"), "jobs", OLD_SPLIT)
        op.drop_column("jobs", "discount_minor")
    else:  # native DROP COLUMN (SQLite >= 3.35): no table rebuild
        op.execute("ALTER TABLE jobs DROP COLUMN discount_minor")
    op.drop_index("ix_coupon_attempts_customer_created", table_name="coupon_attempts")
    for table in reversed(TABLES):
        op.drop_table(table)
