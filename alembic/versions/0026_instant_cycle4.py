"""Instant Cycle 4 — operational readiness (Owner-authorised). Additive only.

`docs/instant_cycle4_contract.md`: notification delivery tracking and retry
(§2), Ops-controlled worker activation audit (§3), scheduler heartbeats
(§4), alert acknowledgement and escalation records (§5).

New tables: `notification_deliveries`, `worker_status_events`,
`alert_acknowledgements`, `alert_escalations` (all append-only) and
`scheduler_heartbeats`. One new NULLABLE column, `notifications.next_attempt_at`,
with an index. No existing column, constraint or row changes.

Append-only tables use the 0023 trigger function on PostgreSQL and
BEFORE UPDATE/DELETE triggers on SQLite.

Downgrade is refused while any new table holds a row or any
`next_attempt_at` is set (delivery, activation and alert audit would be
lost), and always offline (that can't be checked).

Revision ID: 0026_instant_cycle4
Revises: 0025_instant_cycle3
Create Date: 2026-11-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0026_instant_cycle4"
down_revision: Union[str, None] = "0025_instant_cycle3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PG_FUNCTION = "ecohomely_refuse_audit_change"  # created by 0023
APPEND_ONLY = ("notification_deliveries", "worker_status_events", "alert_acknowledgements", "alert_escalations")
TABLES = ("notification_deliveries", "worker_status_events", "alert_acknowledgements", "alert_escalations",
          "scheduler_heartbeats")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _append_only(table: str) -> None:
    if _is_postgresql():
        op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                       f"BEGIN SELECT RAISE(ABORT, '{table} is append-only: {action} is not allowed'); END")


def _drop_append_only(table: str) -> None:
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
    else:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_{action}")


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.add_column("notifications", _ts("next_attempt_at", nullable=True))
    op.create_index("ix_notifications_delivery_status_next_attempt_at", "notifications",
                    ["delivery_status", "next_attempt_at"])

    op.create_table(
        "notification_deliveries",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("notification_id", sa.String(64), nullable=False),
        sa.Column("device_id", sa.String(64), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("provider_message_id", sa.String(200), nullable=True),
        _ts("created_at"),
        sa.CheckConstraint(_in("outcome", ("sent", "simulated", "failed", "token_invalid")),
                           name=op.f("ck_notification_deliveries_outcome_valid")),
        sa.CheckConstraint("attempt >= 1", name=op.f("ck_notification_deliveries_attempt_positive")),
        sa.ForeignKeyConstraint(["notification_id"], ["notifications.id"],
                                name=op.f("fk_notification_deliveries_notification_id_notifications"),
                                ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["device_id"], ["device_tokens.id"],
                                name=op.f("fk_notification_deliveries_device_id_device_tokens"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_deliveries")),
    )
    op.create_index("ix_notification_deliveries_notification_id_id", "notification_deliveries",
                    ["notification_id", "id"])

    op.create_table(
        "worker_status_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("actor_id", sa.String(128), nullable=False),
        _ts("created_at"),
        sa.CheckConstraint(_in("event_type", ("created_inactive", "activated", "deactivated")),
                           name=op.f("ck_worker_status_events_event_type_valid")),
        sa.CheckConstraint("event_type != 'deactivated' OR reason IS NOT NULL",
                           name=op.f("ck_worker_status_events_deactivation_has_reason")),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], name=op.f("fk_worker_status_events_worker_id_workers"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_status_events")),
    )
    op.create_index("ix_worker_status_events_worker_id_id", "worker_status_events", ["worker_id", "id"])

    op.create_table(
        "scheduler_heartbeats",
        sa.Column("task", sa.String(32), nullable=False),
        sa.Column("instance_id", sa.String(64), nullable=False),
        _ts("last_started_at", nullable=True),
        _ts("last_finished_at", nullable=True),
        sa.Column("last_status", sa.String(16), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_error_type", sa.String(128), nullable=True),
        _ts("next_run_at", nullable=True),
        _ts("updated_at"),
        sa.CheckConstraint("last_status IS NULL OR " + _in("last_status", ("ok", "problems", "error",
                                                                           "skipped_locked")),
                           name=op.f("ck_scheduler_heartbeats_last_status_valid")),
        sa.CheckConstraint("consecutive_failures >= 0",
                           name=op.f("ck_scheduler_heartbeats_consecutive_failures_non_negative")),
        sa.PrimaryKeyConstraint("task", name=op.f("pk_scheduler_heartbeats")),
    )

    op.create_table(
        "alert_acknowledgements",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("alert_key", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(48), nullable=False),
        sa.Column("acknowledged_by", sa.String(128), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_acknowledgements")),
        sa.UniqueConstraint("alert_key", name=op.f("uq_alert_acknowledgements_alert_key")),
    )

    op.create_table(
        "alert_escalations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("alert_key", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(48), nullable=False),
        sa.Column("recipients", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        _ts("created_at"),
        sa.CheckConstraint(_in("outcome", ("simulated", "sent", "failed")),
                           name=op.f("ck_alert_escalations_outcome_valid")),
        sa.CheckConstraint("recipients >= 0", name=op.f("ck_alert_escalations_recipients_non_negative")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_escalations")),
        sa.UniqueConstraint("alert_key", name=op.f("uq_alert_escalations_alert_key")),
    )

    for table in APPEND_ONLY:
        _append_only(table)


def _refuse_if_cycle4_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0026 is refused: Cycle 4 data cannot be checked offline.")
    bind = op.get_bind()
    found = {t: n for t in TABLES if (n := bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one())}
    retries = bind.execute(sa.text("SELECT COUNT(*) FROM notifications WHERE next_attempt_at IS NOT NULL")).scalar_one()
    if retries:
        found["notifications.next_attempt_at"] = retries
    if found:
        listed = ", ".join(f"{n} row(s) in {t}" for t, n in found.items())
        raise RuntimeError(f"Refusing to downgrade 0026: {listed} would be lost (delivery, activation, scheduler "
                           f"and alert records).")


def downgrade() -> None:
    _refuse_if_cycle4_data()  # first: a refusal changes nothing
    for table in APPEND_ONLY:
        _drop_append_only(table)
    for table in TABLES:
        op.drop_table(table)  # indexes and constraints go with the table
    op.drop_index("ix_notifications_delivery_status_next_attempt_at", table_name="notifications")
    if _is_postgresql():
        op.drop_column("notifications", "next_attempt_at")
    else:  # native DROP COLUMN (SQLite >= 3.35): no table rebuild, so no CHECK constraint is lost
        op.execute("ALTER TABLE notifications DROP COLUMN next_attempt_at")
