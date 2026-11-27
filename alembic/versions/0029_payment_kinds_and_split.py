"""T-M1b - payment kinds (advance, balance, extra) and the frozen 50/50 split. Additive, one rule relaxed.

- `payments.kind` (default `advance`) and `payments.sequence` (default 1); the rule "one payment per job" becomes "one
  payment per job, kind and sequence" (`uq_payments_job_id_kind_sequence` replaces `uq_payments_job_id`). Every existing
  row is an advance, sequence 1.
- `jobs.advance_minor` and `jobs.balance_minor` (nullable; split rule 50_50_v1: advance = ceil(total / 2)); on PostgreSQL a
  CHECK makes them add up to the total. (On SQLite the columns are added natively, without the CHECK: a native ADD
  COLUMN keeps every other CHECK of `jobs`; SQLite is the test engine only.)

Downgrade is refused while any payment is not an advance of sequence 1 or any job holds a frozen split (that money
information would be lost), and always offline.

Revision ID: 0029_payment_kinds_and_split
Revises: 0028_service_area_routes
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0029_payment_kinds_and_split"
down_revision: Union[str, None] = "0028_service_area_routes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
          "pk": "pk_%(table_name)s"}
KINDS = ("advance", "balance", "extra")
SPLIT_CHECK = ("(advance_minor IS NULL) = (balance_minor IS NULL) AND (advance_minor IS NULL OR "
               "(total_minor IS NOT NULL AND advance_minor >= 0 AND balance_minor >= 0 AND "
               "advance_minor + balance_minor = total_minor))")


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    with op.batch_alter_table("payments", naming_convention=NAMING) as batch:
        batch.add_column(sa.Column("kind", sa.String(16), nullable=False, server_default="advance"))
        batch.add_column(sa.Column("sequence", sa.Integer(), nullable=False, server_default="1"))
        batch.create_check_constraint("kind_valid", "kind IN (" + ", ".join(repr(k) for k in KINDS) + ")")
        batch.create_check_constraint("sequence_positive", "sequence >= 1")
        batch.drop_constraint(op.f("uq_payments_job_id"), type_="unique")
        batch.create_unique_constraint(op.f("uq_payments_job_id_kind_sequence"), ["job_id", "kind", "sequence"])
    op.add_column("jobs", sa.Column("advance_minor", sa.BigInteger(), nullable=True))
    op.add_column("jobs", sa.Column("balance_minor", sa.BigInteger(), nullable=True))
    if _is_postgresql():
        op.create_check_constraint(op.f("ck_jobs_price_split_consistent"), "jobs", SPLIT_CHECK)


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0029 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    found = {
        "payment(s) that are not the advance of sequence 1": bind.execute(sa.text(
            "SELECT COUNT(*) FROM payments WHERE kind <> 'advance' OR sequence <> 1")).scalar_one(),
        "job(s) with a frozen advance/balance split": bind.execute(sa.text(
            "SELECT COUNT(*) FROM jobs WHERE advance_minor IS NOT NULL")).scalar_one(),
    }
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0029: " + ", ".join(f"{v} {k}" for k, v in found.items())
                           + " would be lost.")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    if _is_postgresql():
        op.drop_constraint(op.f("ck_jobs_price_split_consistent"), "jobs", type_="check")
        op.drop_column("jobs", "balance_minor")
        op.drop_column("jobs", "advance_minor")
    else:  # native DROP COLUMN (SQLite >= 3.35): no table rebuild
        op.execute("ALTER TABLE jobs DROP COLUMN balance_minor")
        op.execute("ALTER TABLE jobs DROP COLUMN advance_minor")
    with op.batch_alter_table("payments", naming_convention=NAMING) as batch:
        batch.drop_constraint(op.f("uq_payments_job_id_kind_sequence"), type_="unique")
        batch.drop_constraint(op.f("ck_payments_sequence_positive"), type_="check")
        batch.drop_constraint(op.f("ck_payments_kind_valid"), type_="check")
        batch.create_unique_constraint(op.f("uq_payments_job_id"), ["job_id"])
        batch.drop_column("sequence")
        batch.drop_column("kind")
