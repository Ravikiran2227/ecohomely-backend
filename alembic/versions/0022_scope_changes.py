"""Scope-change MVP (Phase 2.8D). Additive only.

- `scope_changes`: one request by the job's assigned worker (job and worker by
  id only; the job's booked package label as `original_scope`; no financial
  field); statuses `pending` / `approved` / `rejected`; a rejection carries
  its reason; one per worker + Idempotency-Key.
- `scope_change_events`: the append-only audit history (request, decision).

The job tables are untouched. Downgrade is refused while any scope change
exists (dropping them would lose requests and their decisions); offline it
can't be checked, so an offline downgrade is refused.

Revision ID: 0022_scope_changes
Revises: 0021_incidents
Create Date: 2026-10-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0022_scope_changes"
down_revision: Union[str, None] = "0021_incidents"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
CHANGE_TYPES = ("additional_service", "service_upgrade", "quantity_change", "scope_expansion", "scope_reduction",
                "out_of_scope_request", "material_requirement", "customer_request", "work_condition_change", "other")
PRIORITIES = ("low", "medium", "high")
STATUSES = ("pending", "approved", "rejected")
ACTOR_TYPES = ("worker", "operations")
EVENT_TYPES = ("requested", "decided")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "scope_changes",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("change_type", sa.String(32), nullable=False),
        sa.Column("priority", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("original_scope", sa.String(200), nullable=False),
        sa.Column("requested_scope", sa.Text(), nullable=False),
        sa.Column("requested_quantity", sa.Integer(), nullable=True),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(_in("change_type", CHANGE_TYPES), name=op.f("ck_scope_changes_change_type_valid")),
        sa.CheckConstraint(_in("priority", PRIORITIES), name=op.f("ck_scope_changes_priority_valid")),
        sa.CheckConstraint(_in("status", STATUSES), name=op.f("ck_scope_changes_status_valid")),
        sa.CheckConstraint("(status = 'pending') = (decided_at IS NULL)",
                           name=op.f("ck_scope_changes_decision_recorded")),
        sa.CheckConstraint("status != 'rejected' OR decision_reason IS NOT NULL",
                           name=op.f("ck_scope_changes_rejection_has_reason")),
        sa.CheckConstraint("requested_quantity IS NULL OR requested_quantity > 0",
                           name=op.f("ck_scope_changes_requested_quantity_positive")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_scope_changes_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_scope_changes_job_id_jobs"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scope_changes")),
        sa.UniqueConstraint("worker_id", "idempotency_key", name="uq_scope_changes_worker_id_idempotency_key"),
    )
    op.create_index("ix_scope_changes_status_created_at", "scope_changes", ["status", "created_at"])
    op.create_index("ix_scope_changes_worker_id_created_at", "scope_changes", ["worker_id", "created_at"])
    op.create_index("ix_scope_changes_job_id", "scope_changes", ["job_id"])

    op.create_table(
        "scope_change_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scope_change_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(16), nullable=False),
        sa.Column("from_status", sa.String(16), nullable=True),
        sa.Column("to_status", sa.String(16), nullable=True),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("event_type", EVENT_TYPES), name=op.f("ck_scope_change_events_event_type_valid")),
        sa.CheckConstraint(_in("actor_type", ACTOR_TYPES), name=op.f("ck_scope_change_events_actor_type_valid")),
        sa.CheckConstraint("(event_type = 'decided') = (to_status IS NOT NULL)",
                           name=op.f("ck_scope_change_events_decision_recorded")),
        sa.ForeignKeyConstraint(["scope_change_id"], ["scope_changes.id"],
                                name=op.f("fk_scope_change_events_scope_change_id_scope_changes"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scope_change_events")),
    )
    op.create_index("ix_scope_change_events_scope_change_id_id", "scope_change_events", ["scope_change_id", "id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0022 is refused: scope-change rows cannot be checked offline.")
    found = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM scope_changes")).scalar_one()
    if found:
        raise RuntimeError(f"Refusing to downgrade 0022: {found} scope change(s) exist; dropping them would lose "
                           f"requests and their decisions.")
    op.drop_index("ix_scope_change_events_scope_change_id_id", table_name="scope_change_events")
    op.drop_table("scope_change_events")
    op.drop_index("ix_scope_changes_job_id", table_name="scope_changes")
    op.drop_index("ix_scope_changes_worker_id_created_at", table_name="scope_changes")
    op.drop_index("ix_scope_changes_status_created_at", table_name="scope_changes")
    op.drop_table("scope_changes")
