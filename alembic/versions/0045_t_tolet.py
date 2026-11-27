"""S1-T4 - ToLet payments and moderation (PROPOSED contract R1 section 4). Additive.

- `tolet_orders`: the amount and duration from server config at order time, unique provider order and payment ids, one
  capture per order.
- `tolet_listing_states`: per listing, paid-until (`active_until`) and the moderation state 05 decides.
- `tolet_review_items`: the moderation queue (title, area label, pincode, photo count; never a phone or an address).
- `tolet_events`: the outbox Cloud Functions read; APPEND-ONLY (UPDATE / DELETE refused by triggers, TRUNCATE too on
  PostgreSQL).

Downgrade is refused while any ToLet row exists (it would be lost), and always offline.

Revision ID: 0045_t_tolet
Revises: 0044_t_teams_subscriptions
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0045_t_tolet"
down_revision: Union[str, None] = "0044_t_teams_subscriptions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
EVENTS = "tolet_events"
PG_FUNCTION = "tolet_events_append_only"
TABLES = ("tolet_orders", "tolet_listing_states", "tolet_review_items", EVENTS)


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "tolet_orders",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("listing_id", sa.String(128), nullable=False),
        sa.Column("owner_uid", sa.String(128), nullable=False),
        sa.Column("plan_code", sa.String(16), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_order_id", sa.String(64), nullable=False),
        sa.Column("provider_payment_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("captured_at", TZ, nullable=True),
        sa.Column("active_until", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("plan_code IN ('weekly', 'monthly')", name=op.f("ck_tolet_orders_plan_valid")),
        sa.CheckConstraint("status IN ('created', 'captured', 'expired', 'failed')",
                           name=op.f("ck_tolet_orders_status_valid")),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_tolet_orders_amount_positive")),
        sa.CheckConstraint("(status = 'captured') = (provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                           name=op.f("ck_tolet_orders_captured_has_payment")),
        sa.UniqueConstraint("provider_order_id", name=op.f("uq_tolet_orders_provider_order_id")),
        sa.UniqueConstraint("provider_payment_id", name=op.f("uq_tolet_orders_provider_payment_id")),
    )
    op.create_index("ix_tolet_orders_listing_owner", "tolet_orders", ["listing_id", "owner_uid"])
    op.create_table(
        "tolet_listing_states",
        sa.Column("listing_id", sa.String(128), primary_key=True),
        sa.Column("owner_uid", sa.String(128), nullable=False),
        sa.Column("active_until", TZ, nullable=True),
        sa.Column("expiry_sent_for", TZ, nullable=True),
        sa.Column("moderation_state", sa.String(8), nullable=False),
        sa.Column("moderation_reason", sa.String(64), nullable=True),
        sa.Column("moderated_by", sa.String(64), nullable=True),
        sa.Column("moderated_at", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.CheckConstraint("moderation_state IN ('visible', 'hidden')",
                           name=op.f("ck_tolet_listing_states_moderation_valid")),
    )
    op.create_table(
        "tolet_review_items",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("listing_id", sa.String(128), nullable=False),
        sa.Column("owner_uid", sa.String(128), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("area_label", sa.String(80), nullable=False),
        sa.Column("pincode", sa.String(6), nullable=True),
        sa.Column("photo_count", sa.Integer(), nullable=False),
        sa.Column("plan_code", sa.String(16), nullable=True),
        sa.Column("event", sa.String(8), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", TZ, nullable=True),
        sa.Column("decision", sa.String(8), nullable=True),
        sa.CheckConstraint("status IN ('open', 'reviewed')", name=op.f("ck_tolet_review_items_status_valid")),
        sa.CheckConstraint("event IN ('created', 'edited')", name=op.f("ck_tolet_review_items_event_valid")),
        sa.CheckConstraint("photo_count >= 0", name=op.f("ck_tolet_review_items_photo_count_valid")),
    )
    op.create_index("ix_tolet_review_items_status_created", "tolet_review_items", ["status", "created_at"])
    op.create_table(
        EVENTS,
        sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("listing_id", sa.String(128), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.CheckConstraint("event_type IN ('tolet.payment_captured', 'tolet.expired', 'tolet.moderation_changed')",
                           name=op.f("ck_tolet_events_type_valid")),
    )
    if _is_postgresql():
        op.execute(f"CREATE OR REPLACE FUNCTION {PG_FUNCTION}() RETURNS trigger AS $$ BEGIN "
                   f"RAISE EXCEPTION '{EVENTS} is append-only: % is not allowed', TG_OP; END; $$ LANGUAGE plpgsql")
        op.execute(f"CREATE TRIGGER trg_{EVENTS}_append_only BEFORE UPDATE OR DELETE ON {EVENTS} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{EVENTS}_no_truncate BEFORE TRUNCATE ON {EVENTS} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{EVENTS}_no_{action.lower()} BEFORE {action} ON {EVENTS} "
                       f"BEGIN SELECT RAISE(ABORT, '{EVENTS} is append-only: {action} is not allowed'); END")


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0045 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    for table in TABLES:
        count = bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
        if count:
            raise RuntimeError(f"Refusing to downgrade 0045: {count} row(s) of {table} would be lost.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{EVENTS}_no_truncate ON {EVENTS}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{EVENTS}_append_only ON {EVENTS}")
        op.execute(f"DROP FUNCTION IF EXISTS {PG_FUNCTION}()")
    else:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{EVENTS}_no_{action}")
    op.drop_table(EVENTS)
    op.drop_index("ix_tolet_review_items_status_created", table_name="tolet_review_items")
    op.drop_table("tolet_review_items")
    op.drop_table("tolet_listing_states")
    op.drop_index("ix_tolet_orders_listing_owner", table_name="tolet_orders")
    op.drop_table("tolet_orders")
