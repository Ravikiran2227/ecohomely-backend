"""Allow `customer` as an evidence access actor (customers see their own before/after photos).

Revision ID: 0067_customer_photo_audit
Revises: 0066_wallet
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0067_customer_photo_audit"
down_revision: Union[str, None] = "0066_wallet"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAME = "ck_evidence_access_log_actor_type_valid"


def _allow(actors: str) -> None:
    with op.batch_alter_table("evidence_access_log") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), f"actor_type IN ({actors})")


def upgrade() -> None:
    _allow("'worker', 'customer', 'quality_reviewer', 'operations', 'system'")


def downgrade() -> None:
    _allow("'worker', 'quality_reviewer', 'operations', 'system'")
