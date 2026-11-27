"""ANL-RM-001 - the Regular read model (contract section 16.4; T2-83/T2-84).

- `regular_rm_bookings`: one row per Regular booking, the highest-seq snapshot (uids, status, money in paise,
  profession, city, times; no address, coordinates, phone, name or free text).
- `regular_rm_events`: one row per accepted event (append-only timeline for the KPIs).

Downgrade is refused while any row exists, and always offline.

Revision ID: 0048_t_regular_read_model
Revises: 0047_t_reveals_staff_tools
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0048_t_regular_read_model"
down_revision: Union[str, None] = "0047_t_reveals_staff_tools"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TZ = sa.DateTime(timezone=True)
TABLES = ("regular_rm_bookings", "regular_rm_events")


def upgrade() -> None:
    op.create_table(
        "regular_rm_bookings",
        sa.Column("booking_id", sa.String(128), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("last_event_id", sa.String(160), nullable=False),
        sa.Column("last_action", sa.String(40), nullable=False),
        sa.Column("occurred_at", TZ, nullable=False),
        sa.Column("customer_uid", sa.String(128), nullable=True),
        sa.Column("partner_uid", sa.String(128), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("job_stage", sa.String(32), nullable=True),
        sa.Column("profession", sa.String(100), nullable=True),
        sa.Column("city", sa.String(100), nullable=True),
        sa.Column("scheduled_at", TZ, nullable=True),
        sa.Column("time_slot_hour", sa.Integer(), nullable=True),
        sa.Column("booked_at", TZ, nullable=True),
        sa.Column("price_source", sa.String(16), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("additional_work_minor", sa.BigInteger(), nullable=True),
        sa.Column("total_minor", sa.BigInteger(), nullable=True),
        sa.Column("additional_work_status", sa.String(32), nullable=True),
        sa.Column("payment_status", sa.String(16), nullable=False),
        sa.Column("payment_source", sa.String(16), nullable=True),
        sa.Column("customer_payment_confirmed", sa.Boolean(), nullable=False),
        sa.Column("cancelled_by", sa.String(32), nullable=True),
        sa.Column("cancellation_reason_code", sa.String(64), nullable=True),
        sa.Column("invoice_linked", sa.Boolean(), nullable=False),
        sa.Column("completed_with_otp", sa.Boolean(), nullable=False),
        sa.Column("received_at", TZ, nullable=False),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_regular_rm_bookings_seq_positive")),
        sa.CheckConstraint("payment_status IN ('paid', 'unpaid')",
                           name=op.f("ck_regular_rm_bookings_payment_status_valid")),
        sa.CheckConstraint("price_source IN ('server', 'legacy')",
                           name=op.f("ck_regular_rm_bookings_price_source_valid")),
        sa.CheckConstraint("(amount_minor IS NULL OR amount_minor >= 0) AND (additional_work_minor IS NULL OR "
                           "additional_work_minor >= 0) AND (total_minor IS NULL OR total_minor >= 0)",
                           name=op.f("ck_regular_rm_bookings_money_not_negative")),
    )
    op.create_index("ix_regular_rm_bookings_booked", "regular_rm_bookings", ["booked_at"])
    op.create_table(
        "regular_rm_events",
        sa.Column("event_id", sa.String(160), primary_key=True),
        sa.Column("booking_id", sa.String(128), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("occurred_at", TZ, nullable=False),
        sa.Column("received_at", TZ, nullable=False),
        sa.UniqueConstraint("booking_id", "seq", name="uq_regular_rm_events_booking_seq"),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_regular_rm_events_seq_positive")),
    )
    op.create_index("ix_regular_rm_events_action", "regular_rm_events", ["action", "occurred_at"])


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0048 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    lost = {t: n for t in TABLES if (n := bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one())}
    if lost:
        raise RuntimeError(f"Refusing to downgrade 0048: rows would be lost: {lost}.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    op.drop_index("ix_regular_rm_events_action", table_name="regular_rm_events")
    op.drop_table("regular_rm_events")
    op.drop_index("ix_regular_rm_bookings_booked", table_name="regular_rm_bookings")
    op.drop_table("regular_rm_bookings")
