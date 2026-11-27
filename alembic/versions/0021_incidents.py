"""Incident management MVP (Phase 2.8C). Additive only.

- `incidents`: one report by the job's assigned worker (job and worker by id
  only, no customer data); statuses `reported` / `acknowledged` (the only
  ones decided so far); one per worker + Idempotency-Key.
- `incident_notes`: append-only notes by the worker or Operations.
- `incident_events`: the append-only audit history (report, note, status
  change, with actor).

The job tables are untouched. Downgrade is refused while any incident exists
(dropping them would lose safety reports and their audit history); offline
it can't be checked, so an offline downgrade is refused.

Revision ID: 0021_incidents
Revises: 0020_maintenance_cursors
Create Date: 2026-10-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0021_incidents"
down_revision: Union[str, None] = "0020_maintenance_cursors"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
INCIDENT_TYPES = ("safety_hazard", "property_damage", "customer_dispute", "access_problem", "unsafe_work_condition",
                  "chemical_issue", "equipment_problem", "material_problem", "scope_dispute", "customer_behavior",
                  "medical_or_emergency", "other")
SEVERITIES = ("low", "medium", "high", "critical")
STATUSES = ("reported", "acknowledged")
ACTOR_TYPES = ("worker", "operations")
EVENT_TYPES = ("reported", "note_added", "status_changed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "incidents",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False),
        sa.Column("incident_type", sa.String(32), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_in("incident_type", INCIDENT_TYPES), name=op.f("ck_incidents_incident_type_valid")),
        sa.CheckConstraint(_in("severity", SEVERITIES), name=op.f("ck_incidents_severity_valid")),
        sa.CheckConstraint(_in("status", STATUSES), name=op.f("ck_incidents_status_valid")),
        sa.CheckConstraint("(status = 'reported') = (acknowledged_at IS NULL)",
                           name=op.f("ck_incidents_acknowledged_recorded")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_incidents_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_incidents_job_id_jobs"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_incidents")),
        sa.UniqueConstraint("worker_id", "idempotency_key", name="uq_incidents_worker_id_idempotency_key"),
    )
    op.create_index("ix_incidents_status_created_at", "incidents", ["status", "created_at"])
    op.create_index("ix_incidents_worker_id_created_at", "incidents", ["worker_id", "created_at"])
    op.create_index("ix_incidents_job_id", "incidents", ["job_id"])

    op.create_table(
        "incident_notes",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("incident_id", sa.String(64), nullable=False),
        sa.Column("author_type", sa.String(16), nullable=False),
        sa.Column("author_id", sa.String(64), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("author_type", ACTOR_TYPES), name=op.f("ck_incident_notes_author_type_valid")),
        sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"],
                                name=op.f("fk_incident_notes_incident_id_incidents"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_incident_notes")),
        sa.UniqueConstraint("incident_id", "author_type", "author_id", "idempotency_key",
                            name="uq_incident_notes_author_idempotency_key"),
    )
    op.create_index("ix_incident_notes_incident_id_created_at", "incident_notes", ["incident_id", "created_at"])

    op.create_table(
        "incident_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("incident_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("from_status", sa.String(32), nullable=True),
        sa.Column("to_status", sa.String(32), nullable=True),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("note_id", sa.String(64), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("event_type", EVENT_TYPES), name=op.f("ck_incident_events_event_type_valid")),
        sa.CheckConstraint(_in("actor_type", ACTOR_TYPES), name=op.f("ck_incident_events_actor_type_valid")),
        sa.CheckConstraint("(event_type = 'status_changed') = (to_status IS NOT NULL)",
                           name=op.f("ck_incident_events_status_change_recorded")),
        sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"],
                                name=op.f("fk_incident_events_incident_id_incidents"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["note_id"], ["incident_notes.id"],
                                name=op.f("fk_incident_events_note_id_incident_notes"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_incident_events")),
    )
    op.create_index("ix_incident_events_incident_id_id", "incident_events", ["incident_id", "id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0021 is refused: incident rows cannot be checked offline.")
    found = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM incidents")).scalar_one()
    if found:
        raise RuntimeError(f"Refusing to downgrade 0021: {found} incident(s) exist; dropping them would lose "
                           f"safety reports and their audit history.")
    op.drop_index("ix_incident_events_incident_id_id", table_name="incident_events")
    op.drop_table("incident_events")
    op.drop_index("ix_incident_notes_incident_id_created_at", table_name="incident_notes")
    op.drop_table("incident_notes")
    op.drop_index("ix_incidents_job_id", table_name="incidents")
    op.drop_index("ix_incidents_worker_id_created_at", table_name="incidents")
    op.drop_index("ix_incidents_status_created_at", table_name="incidents")
    op.drop_table("incidents")
