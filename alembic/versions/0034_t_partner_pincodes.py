"""T-M2 - partner pincodes on the application (E-03, handover v1.23 10F). Three nullable columns, no data change.

The partner states a home pincode and the pincodes they ask to serve when they apply; Operations approve the final
service pincodes during verification (they may differ from the request). All three live on `worker_applications`:

- `home_pincode` (6 characters), `requested_pincodes` (JSON list) - written by the applicant;
- `approved_pincodes` (JSON list) - written only by the Operations approval.

Downgrade is refused while any of the three holds data (the partner's statement and the approval would be lost) and
always offline.

Revision ID: 0034_t_partner_pincodes
Revises: 0033_t_direct_assignment
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0034_t_partner_pincodes"
down_revision: Union[str, None] = "0033_t_direct_assignment"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = ("home_pincode", "requested_pincodes", "approved_pincodes")


def upgrade() -> None:
    op.add_column("worker_applications", sa.Column("home_pincode", sa.String(6), nullable=True))
    op.add_column("worker_applications", sa.Column("requested_pincodes", sa.JSON(), nullable=True))
    op.add_column("worker_applications", sa.Column("approved_pincodes", sa.JSON(), nullable=True))


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0034 is refused: its data cannot be checked offline.")
    held = " OR ".join(f"{c} IS NOT NULL" for c in COLUMNS)
    count = op.get_bind().execute(sa.text(f"SELECT COUNT(*) FROM worker_applications WHERE {held}")).scalar_one()
    if count:
        raise RuntimeError(f"Refusing to downgrade 0034: {count} application(s) hold partner pincodes.")
    for column in reversed(COLUMNS):
        op.drop_column("worker_applications", column)
