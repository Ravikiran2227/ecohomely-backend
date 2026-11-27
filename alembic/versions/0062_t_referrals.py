"""Contract 17.3 (GRW-REF-001; NEW / RECONSTRUCTED, CR-T90) - customer referrals.

- `customer_referral_codes`: one code per customer.
- `customer_referrals`: one row per referred customer (unique): pending -> held -> granted | refused (reason required);
  a referrer is never the referred customer unless the row is refused (`self_referral`); held/granted rows name the
  qualifying job and the date the reward becomes available; granted rows name the referrer's reward coupon.
No change to existing tables. Downgrade is refused while any row exists, and always offline.

Revision ID: 0062_t_referrals
Revises: 0061_t_coupons
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0062_t_referrals"
down_revision: Union[str, None] = "0061_t_coupons"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("customer_referral_codes", "customer_referrals")
STATUSES = ("pending", "held", "granted", "refused")
REASONS = ("self_referral", "recycled_number", "same_device", "same_payment_method", "refunded", "limit_reached",
           "referrer_inactive")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "customer_referral_codes",
        sa.Column("customer_id", sa.String(64), sa.ForeignKey(
            "customers.id", ondelete="RESTRICT", name=op.f("fk_customer_referral_codes_customer")), primary_key=True),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.UniqueConstraint("code", name=op.f("uq_customer_referral_codes_code")),
    )
    ck = "ck_customer_referrals_"
    op.create_table(
        "customer_referrals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("referrer_id", sa.String(64), sa.ForeignKey(
            "customers.id", ondelete="RESTRICT", name=op.f("fk_customer_referrals_referrer")), nullable=False),
        sa.Column("referred_id", sa.String(64), sa.ForeignKey(
            "customers.id", ondelete="RESTRICT", name=op.f("fk_customer_referrals_referred")), nullable=False),
        sa.Column("referred_phone_sha256", sa.String(64), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("refuse_reason", sa.String(32), nullable=True),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_customer_referrals_job")), nullable=True),
        sa.Column("available_from", TZ, nullable=True),
        sa.Column("referrer_coupon_id", sa.String(40), sa.ForeignKey(
            "marketing_coupons.id", ondelete="RESTRICT", name=op.f("fk_customer_referrals_referrer_coupon")),
            nullable=True),
        sa.Column("referred_coupon_id", sa.String(40), sa.ForeignKey(
            "marketing_coupons.id", ondelete="RESTRICT", name=op.f("fk_customer_referrals_referred_coupon")),
            nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("referred_id", name=op.f("uq_customer_referrals_referred_id")),
        sa.CheckConstraint(_in("status", STATUSES), name=op.f(ck + "status_valid")),
        sa.CheckConstraint("refuse_reason IS NULL OR " + _in("refuse_reason", REASONS), name=op.f(ck + "reason_valid")),
        sa.CheckConstraint("(status = 'refused') = (refuse_reason IS NOT NULL)", name=op.f(ck + "refused_has_reason")),
        sa.CheckConstraint("referrer_id <> referred_id OR status = 'refused'", name=op.f(ck + "not_self")),
        sa.CheckConstraint("status NOT IN ('held', 'granted') OR (job_id IS NOT NULL AND available_from IS NOT NULL)",
                           name=op.f(ck + "held_has_job")),
        sa.CheckConstraint("(status = 'granted') = (referrer_coupon_id IS NOT NULL)",
                           name=op.f(ck + "granted_has_reward")),
    )
    op.create_index("ix_customer_referrals_referrer", "customer_referrals", ["referrer_id", "status"])
    op.create_index("ix_customer_referrals_status", "customer_referrals", ["status"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0062 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0062: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    op.drop_index("ix_customer_referrals_status", table_name="customer_referrals")
    op.drop_index("ix_customer_referrals_referrer", table_name="customer_referrals")
    for table in reversed(TABLES):
        op.drop_table(table)
