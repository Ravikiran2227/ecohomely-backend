"""Tips, partner bank accounts and withdrawals.

Revision ID: 0066_wallet
Revises: 0065_job_messages
"""

from typing import Sequence, Union

from alembic import op

from app.wallet.models import BankAccount, JobTip, Withdrawal

revision: str = "0066_wallet"
down_revision: Union[str, None] = "0065_job_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    for model in (JobTip, BankAccount, Withdrawal):
        model.__table__.create(bind)


def downgrade() -> None:
    bind = op.get_bind()
    for model in (Withdrawal, BankAccount, JobTip):
        model.__table__.drop(bind)
