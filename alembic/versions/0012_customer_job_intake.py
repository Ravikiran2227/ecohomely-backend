"""Customer job intake (Module 54): `customers`, the job's owning customer
(`jobs.customer_id`), the creating request's idempotency key and
fingerprint (one job per customer + key, partial unique index), and the
`requested` / `validated` / `dispatch_ready` job events.

Downgrade limitation: customer accounts, job ownership and the three intake
event types cannot be stored under 0011, and no 0011 event type has their
meaning. The downgrade refuses while any customer, customer-owned job or
intake event exists, unless run with `-x discard_customer_job_intake=true`,
which deletes the intake events and drops the customer data (explicitly
destructive). Offline (--sql) the data can't be checked, so the flag is
required there.

Revision ID: 0012_customer_job_intake
Revises: 0011_worker_schedule_exceptions
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0012_customer_job_intake"
down_revision: Union[str, None] = "0011_worker_schedule_exceptions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
EVENTS_0008 = (
    "offered", "accepted", "journey_started", "arrived", "scope_confirmed", "started", "checklist_completed",
    "evidence_submitted", "customer_confirmed", "quality_review_started", "quality_passed",
    "quality_failed", "offer_rejected", "customer_declined", "dispatch_reopened",
)
INTAKE_EVENTS = ("requested", "validated", "dispatch_ready")
EVENTS_0012 = (*INTAKE_EVENTS, *EVENTS_0008)
# `alembic -x discard_customer_job_intake=true downgrade ...`
DISCARD_FLAG = "discard_customer_job_intake"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set_event_types(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("job_events") as batch:
        batch.drop_constraint(op.f("ck_job_events_type_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_job_events_type_valid"), _in("event_type", values))


def upgrade() -> None:
    op.create_table(
        "customers",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_customers")),
    )
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("customer_id", sa.String(64), nullable=True))
        batch.add_column(sa.Column("idempotency_key", sa.String(128), nullable=True))
        batch.add_column(sa.Column("request_fingerprint", sa.String(64), nullable=True))
        batch.create_foreign_key(op.f("fk_jobs_customer_id_customers"), "customers",
                                 ["customer_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_jobs_customer_id_created_at", "jobs", ["customer_id", "created_at"])
    op.create_index(
        "uq_jobs_customer_id_idempotency_key", "jobs", ["customer_id", "idempotency_key"], unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"), sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )
    _set_event_types(EVENTS_0012)


def _discard_intake_data_or_refuse() -> None:
    """Intake data is never dropped silently. Without the flag: online,
    refused before any change if customers, customer-owned jobs or intake
    events exist; offline, refused outright. With the flag: the intake
    events are deleted, then the columns and table are dropped (the jobs
    themselves are kept, without their owner)."""
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if context.is_offline_mode():
        if not discard:
            raise RuntimeError(f"Offline downgrade of 0012 drops customer intake data; pass `-x {DISCARD_FLAG}=true`.")
    else:
        bind = op.get_bind()
        counts = {
            "customer(s)": bind.execute(sa.text("SELECT COUNT(*) FROM customers")).scalar_one(),
            "customer-owned job(s)": bind.execute(
                sa.text("SELECT COUNT(*) FROM jobs WHERE customer_id IS NOT NULL")).scalar_one(),
            "intake job event(s)": bind.execute(
                sa.text(f"SELECT COUNT(*) FROM job_events WHERE {_in('event_type', INTAKE_EVENTS)}")).scalar_one(),
        }
        found = {name: n for name, n in counts.items() if n}
        if found and not discard:
            listed = ", ".join(f"{n} {name}" for name, n in found.items())
            raise RuntimeError(
                f"Refusing to downgrade 0012: {listed} cannot be stored under the 0011 schema and would be "
                f"deleted. Back up customers, jobs and job_events, then rerun with `-x {DISCARD_FLAG}=true`."
            )
    if discard:
        op.execute(f"DELETE FROM job_events WHERE {_in('event_type', INTAKE_EVENTS)}")


def downgrade() -> None:
    _discard_intake_data_or_refuse()  # first: a refusal changes nothing
    _set_event_types(EVENTS_0008)
    op.drop_index("uq_jobs_customer_id_idempotency_key", table_name="jobs")
    op.drop_index("ix_jobs_customer_id_created_at", table_name="jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint(op.f("fk_jobs_customer_id_customers"), type_="foreignkey")
        batch.drop_column("request_fingerprint")
        batch.drop_column("idempotency_key")
        batch.drop_column("customer_id")
    op.drop_table("customers")
