"""Stage 3 FIN-PAY-006 (contract section 16.2, C8) - Regular online payment.

- `regular_payment_orders`: one open (`created`) order per booking; provider order and payment ids unique; the amount
  is the server's (from the Functions callable); `captured` needs the payment id and time.
- `regular_payment_events`: the outbox the Functions pull (`regular.payment_captured`, one per order; seq = cursor).

Downgrade is refused while any row exists, and always offline.

Revision ID: 0052_t_regular_payments
Revises: 0051_t_console_parity_b
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0052_t_regular_payments"
down_revision: Union[str, None] = "0051_t_console_parity_b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("regular_payment_orders", "regular_payment_events")


def upgrade() -> None:
    op.create_table(
        "regular_payment_orders",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("booking_id", sa.String(128), nullable=False),
        sa.Column("customer_uid", sa.String(128), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("provider_order_id", sa.String(64), nullable=False),
        sa.Column("provider_payment_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("captured_at", TZ, nullable=True),
        sa.Column("capture_source", sa.String(8), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("provider_order_id", name=op.f("uq_regular_payment_orders_provider_order_id")),
        sa.UniqueConstraint("provider_payment_id", name=op.f("uq_regular_payment_orders_provider_payment_id")),
        sa.CheckConstraint("status IN ('created', 'captured', 'expired', 'failed')",
                           name=op.f("ck_regular_payment_orders_status_valid")),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_regular_payment_orders_amount_positive")),
        sa.CheckConstraint("(status = 'captured') = (provider_payment_id IS NOT NULL AND captured_at IS NOT NULL)",
                           name=op.f("ck_regular_payment_orders_captured_has_payment")),
    )
    op.create_index("uq_regular_payment_orders_open", "regular_payment_orders", ["booking_id"], unique=True,
                    postgresql_where=sa.text("status = 'created'"), sqlite_where=sa.text("status = 'created'"))
    op.create_index("ix_regular_payment_orders_customer", "regular_payment_orders", ["customer_uid", "created_at"])
    op.create_table(
        "regular_payment_events",
        sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("booking_id", sa.String(128), nullable=False),
        sa.Column("order_id", sa.String(64), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("captured_at", TZ, nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.UniqueConstraint("order_id", name=op.f("uq_regular_payment_events_order_id")),
        sa.CheckConstraint("event_type IN ('regular.payment_captured')",
                           name=op.f("ck_regular_payment_events_type_valid")),
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0052 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    rows = {t: bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in TABLES}
    if any(rows.values()):
        raise RuntimeError(f"Refusing to downgrade 0052: rows would be lost: { {t: n for t, n in rows.items() if n} }.")
    for table in reversed(TABLES):
        op.drop_table(table)
