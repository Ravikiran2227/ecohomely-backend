"""S1-T2 - scheduled bookings (handover 10J, STRENGTHEN_SPRINT_PACK S1-T2). Additive.

- `jobs.booking_timing` (nullable): `asap` or `scheduled` as the customer booked it; null for jobs created before this
  revision (they are all ASAP: scheduled booking was refused until now). On PostgreSQL a CHECK keeps the two values. (On
  SQLite the column is added natively, without the CHECK: a native ADD COLUMN keeps every other CHECK of `jobs`; SQLite
  is the test engine only.)
- index `ix_jobs_status_booking_timing_scheduled_at` for the release (24 h before start) and the scheduled auto-cancel
  (60 min before start) scans.

Downgrade is refused while any job is a scheduled booking (its timing would be lost and it would then be treated as
ASAP by the auto-cancel), and always offline.

Revision ID: 0042_t_scheduled_bookings
Revises: 0041_t2_consent_erasure_holds
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0042_t_scheduled_bookings"
down_revision: Union[str, None] = "0041_t2_consent_erasure_holds"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TIMING_CHECK = "booking_timing IS NULL OR booking_timing IN ('asap', 'scheduled')"
INDEX = "ix_jobs_status_booking_timing_scheduled_at"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.add_column("jobs", sa.Column("booking_timing", sa.String(16), nullable=True))
    if _is_postgresql():
        op.create_check_constraint(op.f("ck_jobs_booking_timing_valid"), "jobs", TIMING_CHECK)
    op.create_index(INDEX, "jobs", ["status", "booking_timing", "scheduled_at"])


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0042 is refused: its data cannot be checked offline.")
    count = op.get_bind().execute(sa.text(
        "SELECT COUNT(*) FROM jobs WHERE booking_timing = 'scheduled'")).scalar_one()
    if count:
        raise RuntimeError(f"Refusing to downgrade 0042: {count} scheduled booking(s) would lose their timing.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    op.drop_index(INDEX, table_name="jobs")
    if _is_postgresql():
        op.drop_constraint(op.f("ck_jobs_booking_timing_valid"), "jobs", type_="check")
        op.drop_column("jobs", "booking_timing")
    else:  # native DROP COLUMN (SQLite >= 3.35): no table rebuild
        op.execute("ALTER TABLE jobs DROP COLUMN booking_timing")
