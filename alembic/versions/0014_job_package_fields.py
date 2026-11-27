"""Job package fields (Phase 8B-1): `jobs.package_id`, `jobs.package_version`
and `jobs.quantity`, all nullable.

- A package-based booking stores the catalog package version it was made
  with and its unit count; `package_name` and `estimated_duration_minutes`
  stay the snapshot the job was created with.
- All three are NULL or all three are set; `quantity` is NULL or >= 1.

Existing jobs are untouched: all three stay NULL. Nothing is backfilled.

Downgrade limitation: a package-based job's package data cannot be stored
under 0013. The downgrade refuses while any job has a package, unless run
with `-x discard_job_package_fields=true`, which drops the columns and their
data (explicitly destructive; the jobs themselves are kept, with their
`package_name` and duration). Offline (--sql) the data can't be checked, so
the flag is required there.

Revision ID: 0014_job_package_fields
Revises: 0013_customer_identity_mapping
Create Date: 2026-10-11
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0014_job_package_fields"
down_revision: Union[str, None] = "0013_customer_identity_mapping"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# `alembic -x discard_job_package_fields=true downgrade ...`
DISCARD_FLAG = "discard_job_package_fields"


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("package_id", sa.String(100), nullable=True))
        batch.add_column(sa.Column("package_version", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("quantity", sa.Integer(), nullable=True))
        batch.create_check_constraint(
            op.f("ck_jobs_package_fields_complete"),
            "(package_id IS NULL) = (package_version IS NULL) AND (package_id IS NULL) = (quantity IS NULL)",
        )
        batch.create_check_constraint(op.f("ck_jobs_quantity_positive"), "quantity IS NULL OR quantity >= 1")


def _discard_package_data_or_refuse() -> None:
    """Package data is never dropped silently. Without the flag: online,
    refused before any change if any job has a package; offline, refused
    outright."""
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if discard:
        return
    if context.is_offline_mode():
        raise RuntimeError(f"Offline downgrade of 0014 drops job package data; pass `-x {DISCARD_FLAG}=true`.")
    packaged = op.get_bind().execute(sa.text(
        "SELECT COUNT(*) FROM jobs WHERE package_id IS NOT NULL")).scalar_one()
    if packaged:
        raise RuntimeError(
            f"Refusing to downgrade 0014: {packaged} job(s) were booked with a catalog package whose package id, "
            f"version and quantity cannot be stored under the 0013 schema and would be lost. Back up jobs, "
            f"then rerun with `-x {DISCARD_FLAG}=true`."
        )


def downgrade() -> None:
    _discard_package_data_or_refuse()  # first: a refusal changes nothing
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint(op.f("ck_jobs_quantity_positive"), type_="check")
        batch.drop_constraint(op.f("ck_jobs_package_fields_complete"), type_="check")
        batch.drop_column("quantity")
        batch.drop_column("package_version")
        batch.drop_column("package_id")
