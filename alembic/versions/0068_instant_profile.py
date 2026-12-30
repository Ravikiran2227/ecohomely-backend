"""Instant application: experience and about; police certificate and safety kit documents.

Revision ID: 0068_instant_profile
Revises: 0067_customer_photo_audit
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0068_instant_profile"
down_revision: Union[str, None] = "0067_customer_photo_audit"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAME = "ck_worker_kyc_documents_doc_type_valid"


def _allow(types: str) -> None:
    with op.batch_alter_table("worker_kyc_documents") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), f"doc_type IN ({types})")


def upgrade() -> None:
    op.add_column("worker_applications", sa.Column("experience_years", sa.Integer(), nullable=True))
    op.add_column("worker_applications", sa.Column("about", sa.String(200), nullable=True))
    _allow("'aadhaar', 'pan', 'bank', 'photo', 'police', 'tool_kit'")


def downgrade() -> None:
    # Fails if police or tool_kit rows exist: KYC records are never deleted by a migration.
    _allow("'aadhaar', 'pan', 'bank', 'photo'")
    op.drop_column("worker_applications", "about")
    op.drop_column("worker_applications", "experience_years")
