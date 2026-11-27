"""T-M3 - server-priced extra work, two-way ratings and two-person refund requests.

- `extra_work_items` (rule C2, E-80 to E-82): the new columns `catalogue_item_id`, `quantity`, `unit_amount_minor` (a
  server-priced line) and `payment_id` (the `extra` payment order the approved item sits in); the rule "one proposed item
  per job" (`uq_extra_work_items_one_proposed`) is dropped because one proposal now holds several lines; the charge status
  CHECK also accepts `awaiting_payment` and `collected`.
- `job_ratings` (E-90): one rating per job and party (customer, partner), stars 1 to 5, tags, comment.
- `refund_requests` (E-95): a refund asked for by one person and decided by a DIFFERENT person.

Downgrade is refused while any of this holds data that the earlier shape cannot express (several proposed items on a job, a
priced line, an extra payment link, a collected/awaiting charge, any rating or refund request), and always offline.

Revision ID: 0039_t_m3_extras_ratings_refunds
Revises: 0038_t_tracking
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0039_t_m3_extras_ratings_refunds"
down_revision: Union[str, None] = "0038_t_tracking"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHARGE_OLD = ("not_collected",)
CHARGE_NEW = ("not_collected", "awaiting_payment", "collected")
REFUND_REASONS = ("cancellation", "late_capture", "service_issue", "duplicate_payment", "goodwill", "other")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set_charge_check(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("extra_work_items") as batch:
        batch.drop_constraint(op.f("ck_extra_work_items_charge_status_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_extra_work_items_charge_status_valid"), _in("charge_status", values))


def upgrade() -> None:
    op.drop_index("uq_extra_work_items_one_proposed", table_name="extra_work_items")
    with op.batch_alter_table("extra_work_items") as batch:
        batch.add_column(sa.Column("catalogue_item_id", sa.String(64), nullable=True))
        batch.add_column(sa.Column("quantity", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("unit_amount_minor", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("payment_id", sa.String(64), nullable=True))
    _set_charge_check(CHARGE_NEW)

    op.create_table(
        "job_ratings",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_job_ratings_job_id_jobs")), nullable=False),
        sa.Column("party", sa.String(8), nullable=False),
        sa.Column("rater_id", sa.String(64), nullable=False),
        sa.Column("ratee_id", sa.String(64), nullable=True),
        sa.Column("stars", sa.Integer(), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", "party", name="uq_job_ratings_job_id_party"),
        sa.CheckConstraint(_in("party", ("customer", "partner")), name=op.f("ck_job_ratings_party_valid")),
        sa.CheckConstraint("stars BETWEEN 1 AND 5", name=op.f("ck_job_ratings_stars_valid")),
    )

    op.create_table(
        "refund_requests",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("payment_id", sa.String(64), sa.ForeignKey(
            "payments.id", ondelete="RESTRICT", name=op.f("fk_refund_requests_payment_id_payments")), nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey(
            "jobs.id", ondelete="RESTRICT", name=op.f("fk_refund_requests_job_id_jobs")), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(24), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("requested_role", sa.String(8), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("refund_id", sa.String(64), nullable=True),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_refund_requests_amount_positive")),
        sa.CheckConstraint(_in("state", ("pending", "approved", "rejected")), name=op.f("ck_refund_requests_state_valid")),
        sa.CheckConstraint(_in("reason", REFUND_REASONS), name=op.f("ck_refund_requests_reason_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> requested_by",
                           name=op.f("ck_refund_requests_two_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_by IS NULL)", name=op.f("ck_refund_requests_decision_recorded")),
    )
    op.create_index("ix_refund_requests_payment_id", "refund_requests", ["payment_id"])
    op.create_index("ix_refund_requests_state_requested_at", "refund_requests", ["state", "requested_at"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0039 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    held = {table: bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            for table in ("job_ratings", "refund_requests")}
    shaped = bind.execute(sa.text(
        "SELECT COUNT(*) FROM extra_work_items WHERE catalogue_item_id IS NOT NULL OR quantity IS NOT NULL "
        "OR unit_amount_minor IS NOT NULL OR payment_id IS NOT NULL OR charge_status <> 'not_collected'")).scalar_one()
    many = bind.execute(sa.text(
        "SELECT COUNT(*) FROM (SELECT job_id FROM extra_work_items WHERE status = 'proposed' GROUP BY job_id "
        "HAVING COUNT(*) > 1) AS t")).scalar_one()
    if any(held.values()) or shaped or many:
        raise RuntimeError(f"Refusing to downgrade 0039: {held} rows, {shaped} C2/charged extra-work items and {many} "
                           "jobs with several proposed items would be lost or break the earlier rule.")
    op.drop_index("ix_refund_requests_state_requested_at", table_name="refund_requests")
    op.drop_index("ix_refund_requests_payment_id", table_name="refund_requests")
    op.drop_table("refund_requests")
    op.drop_table("job_ratings")
    _set_charge_check(CHARGE_OLD)
    with op.batch_alter_table("extra_work_items") as batch:
        batch.drop_column("payment_id")
        batch.drop_column("unit_amount_minor")
        batch.drop_column("quantity")
        batch.drop_column("catalogue_item_id")
    op.create_index("uq_extra_work_items_one_proposed", "extra_work_items", ["job_id"], unique=True,
                    postgresql_where=sa.text("status = 'proposed'"), sqlite_where=sa.text("status = 'proposed'"))
