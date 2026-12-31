"""Cashfree payments: `payments` and `payment_webhook_events` accept the `cashfree` provider.

`PAYMENT_PROVIDER=cashfree` was added without widening the 0024 rule (mock, razorpay), so every Cashfree advance was
refused by the database. No data changes. Downgrade is refused while a Cashfree row exists, and always offline.

Revision ID: 0069_cashfree_provider
Revises: 0068_instant_profile
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0069_cashfree_provider"
down_revision: Union[str, None] = "0068_instant_profile"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("payments", "payment_webhook_events")


def _allow(providers: str) -> None:
    for table in TABLES:
        name = op.f(f"ck_{table}_provider_valid")
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(name, type_="check")
            batch.create_check_constraint(name, f"provider IN ({providers})")


def upgrade() -> None:
    _allow("'mock', 'razorpay', 'cashfree'")


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0069 is refused: its data cannot be checked offline.")
    for table in TABLES:
        rows = op.get_bind().execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE provider = 'cashfree'")).scalar_one()
        if rows:
            raise RuntimeError(f"Refusing to downgrade 0069: {rows} Cashfree row(s) in {table}.")
    _allow("'mock', 'razorpay'")
