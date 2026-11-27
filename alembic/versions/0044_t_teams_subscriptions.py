"""S1-T3 - Team partners and subscription billing (PROPOSED contract R1 sections 2-3). Additive.

- `worker_applications.partner_type` (nullable; `solo` / `team`; null = solo, earlier applications).
- `worker_subscriptions.period_start` (nullable; the paid period's start).
- `worker_teams`, `worker_team_members` (at most ONE active membership per person: partial unique index),
  `worker_team_invites` (a SHA-256 hash and a masked form of the invited phone; never the number).
- `subscription_orders` (its own table: amount from server config, unique provider order and payment ids, one capture).

On SQLite the two columns are added natively without CHECKs (SQLite is the test engine only); PostgreSQL gets them.
Downgrade is refused while any S1-T3 data exists (it would be lost), and always offline.

Revision ID: 0044_t_teams_subscriptions
Revises: 0043_t2_review1_fixes
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0044_t_teams_subscriptions"
down_revision: Union[str, None] = "0043_t2_review1_fixes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIVE_ONLY = "status = 'active'"
TZ = sa.DateTime(timezone=True)


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.add_column("worker_applications", sa.Column("partner_type", sa.String(8), nullable=True))
    op.add_column("worker_subscriptions", sa.Column("period_start", TZ, nullable=True))
    if _is_postgresql():
        op.create_check_constraint(op.f("ck_worker_applications_partner_type_valid"), "worker_applications",
                                   "partner_type IS NULL OR partner_type IN ('solo', 'team')")

    op.create_table(
        "worker_teams",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("owner_subject", sa.String(128), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("owner_subject", name=op.f("uq_worker_teams_owner_subject")),
    )
    op.create_table(
        "worker_team_members",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("team_id", sa.String(64), sa.ForeignKey("worker_teams.id", ondelete="RESTRICT",
                                                         name=op.f("fk_worker_team_members_team_id_worker_teams")),
                  nullable=False),
        sa.Column("auth_subject", sa.String(128), nullable=False),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("joined_at", TZ, nullable=False),
        sa.Column("ended_at", TZ, nullable=True),
        sa.Column("end_reason", sa.String(64), nullable=True),
        sa.CheckConstraint("role IN ('owner', 'member')", name=op.f("ck_worker_team_members_role_valid")),
        sa.CheckConstraint("status IN ('active', 'removed', 'left')", name=op.f("ck_worker_team_members_status_valid")),
        sa.CheckConstraint("(status = 'active') = (ended_at IS NULL)",
                           name=op.f("ck_worker_team_members_ended_when_not_active")),
    )
    op.create_index("uq_worker_team_members_one_active", "worker_team_members", ["auth_subject"], unique=True,
                    sqlite_where=sa.text(ACTIVE_ONLY), postgresql_where=sa.text(ACTIVE_ONLY))
    op.create_index("ix_worker_team_members_team_status", "worker_team_members", ["team_id", "status"])
    op.create_table(
        "worker_team_invites",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("team_id", sa.String(64), sa.ForeignKey("worker_teams.id", ondelete="RESTRICT",
                                                         name=op.f("fk_worker_team_invites_team_id_worker_teams")),
                  nullable=False),
        sa.Column("phone_hash", sa.String(64), nullable=False),
        sa.Column("phone_masked", sa.String(20), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("created_by_subject", sa.String(128), nullable=False),
        sa.Column("accepted_by_subject", sa.String(128), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("status IN ('pending', 'accepted', 'expired', 'revoked')",
                           name=op.f("ck_worker_team_invites_status_valid")),
        sa.CheckConstraint("(status = 'accepted') = (accepted_by_subject IS NOT NULL)",
                           name=op.f("ck_worker_team_invites_accepted_by_when_accepted")),
    )
    op.create_index("ix_worker_team_invites_team_status", "worker_team_invites", ["team_id", "status"])
    op.create_table(
        "subscription_orders",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("auth_subject", sa.String(128), nullable=False),
        sa.Column("team_id", sa.String(64), nullable=True),
        sa.Column("plan", sa.String(8), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_order_id", sa.String(64), nullable=False),
        sa.Column("provider_payment_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("captured_at", TZ, nullable=True),
        sa.Column("period_end_after", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("plan IN ('solo', 'team')", name=op.f("ck_subscription_orders_plan_valid")),
        sa.CheckConstraint("status IN ('created', 'captured', 'expired', 'failed')",
                           name=op.f("ck_subscription_orders_status_valid")),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_subscription_orders_amount_positive")),
        sa.CheckConstraint("(status = 'captured') = (provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                           name=op.f("ck_subscription_orders_captured_has_payment")),
        sa.UniqueConstraint("provider_order_id", name=op.f("uq_subscription_orders_provider_order_id")),
        sa.UniqueConstraint("provider_payment_id", name=op.f("uq_subscription_orders_provider_payment_id")),
    )
    op.create_index("ix_subscription_orders_subject_status", "subscription_orders", ["auth_subject", "status"])


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0044 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    checks = {
        "teams": "SELECT COUNT(*) FROM worker_teams",
        "team invites": "SELECT COUNT(*) FROM worker_team_invites",
        "subscription orders": "SELECT COUNT(*) FROM subscription_orders",
        "partner types": "SELECT COUNT(*) FROM worker_applications WHERE partner_type IS NOT NULL",
        "paid periods": "SELECT COUNT(*) FROM worker_subscriptions WHERE period_start IS NOT NULL",
    }
    for name, sql in checks.items():
        count = bind.execute(sa.text(sql)).scalar_one()
        if count:
            raise RuntimeError(f"Refusing to downgrade 0044: {count} row(s) of {name} would be lost.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    op.drop_index("ix_subscription_orders_subject_status", table_name="subscription_orders")
    op.drop_table("subscription_orders")
    op.drop_index("ix_worker_team_invites_team_status", table_name="worker_team_invites")
    op.drop_table("worker_team_invites")
    op.drop_index("ix_worker_team_members_team_status", table_name="worker_team_members")
    op.drop_index("uq_worker_team_members_one_active", table_name="worker_team_members")
    op.drop_table("worker_team_members")
    op.drop_table("worker_teams")
    if _is_postgresql():
        op.drop_constraint(op.f("ck_worker_applications_partner_type_valid"), "worker_applications", type_="check")
        op.drop_column("worker_subscriptions", "period_start")
        op.drop_column("worker_applications", "partner_type")
    else:  # native DROP COLUMN (SQLite >= 3.35): no table rebuild
        op.execute("ALTER TABLE worker_subscriptions DROP COLUMN period_start")
        op.execute("ALTER TABLE worker_applications DROP COLUMN partner_type")
