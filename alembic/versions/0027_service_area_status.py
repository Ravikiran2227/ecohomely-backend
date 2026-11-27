"""T-B1 - per-pincode service status with two-person approval and audit. Additive only.

New tables (nothing existing changes):

- `service_area_pincodes`       one row per pincode: Regular status and Instant status
                                (live / pilot / waitlist / not_served), zone, city_id and the
                                Instant promotion block.
- `service_area_status_changes` the approval workflow (proposer != decider; emergency suspension
                                with a 24-hour confirmation deadline; one open change per
                                pincode and product).
- `service_area_audit_events`   append-only (the 0023 trigger function on PostgreSQL, BEFORE
                                UPDATE/DELETE triggers on SQLite).

No data is loaded here: the table is seeded once, audited, from the owner's area list
(`app/service_area/table.py`, SHA-256 checked).

Downgrade is refused while any of the three tables holds a row (the audit trail would be lost),
and always offline (that cannot be checked).

Revision ID: 0027_service_area_status
Revises: 0026_instant_cycle4
Create Date: 2026-11-17
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0027_service_area_status"
down_revision: Union[str, None] = "0026_instant_cycle4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PG_FUNCTION = "ecohomely_refuse_audit_change"  # created by 0023
AUDIT_TABLE = "service_area_audit_events"
TABLES = ("service_area_pincodes", "service_area_status_changes", AUDIT_TABLE)
STATUSES = ("live", "pilot", "waitlist", "not_served")
PRODUCTS = ("regular", "instant")
KINDS = ("status_change", "unblock_instant", "emergency_suspension")
STATES = ("pending", "approved", "rejected", "withdrawn", "unconfirmed", "confirmed")
EVENTS = ("seeded", "proposed", "approved", "rejected", "withdrawn", "suspended", "suspension_confirmed",
          "suspension_escalated", "unblocked")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _ts(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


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


def upgrade() -> None:
    op.create_table(
        "service_area_pincodes",
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("city_id", sa.String(32), nullable=False),
        sa.Column("zone", sa.String(64), nullable=False),
        sa.Column("regular_status", sa.String(16), nullable=False),
        sa.Column("instant_status", sa.String(16), nullable=False),
        sa.Column("instant_promotion_blocked", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_in("regular_status", STATUSES), name=op.f("ck_service_area_pincodes_regular_status_valid")),
        sa.CheckConstraint(_in("instant_status", STATUSES), name=op.f("ck_service_area_pincodes_instant_status_valid")),
        sa.CheckConstraint("length(pincode) = 6", name=op.f("ck_service_area_pincodes_pincode_six_characters")),
        sa.PrimaryKeyConstraint("pincode", name=op.f("pk_service_area_pincodes")),
    )

    op.create_table(
        "service_area_status_changes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("product", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("from_status", sa.String(16), nullable=False),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("proposed_by", sa.String(128), nullable=False),
        _ts("proposed_at"),
        sa.Column("decided_by", sa.String(128), nullable=True),
        _ts("decided_at", nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        _ts("confirm_by", nullable=True),
        _ts("escalated_at", nullable=True),
        sa.Column("owner_confirmation_ref", sa.Text(), nullable=True),
        sa.CheckConstraint(_in("product", PRODUCTS), name=op.f("ck_service_area_status_changes_product_valid")),
        sa.CheckConstraint(_in("kind", KINDS), name=op.f("ck_service_area_status_changes_kind_valid")),
        sa.CheckConstraint(_in("state", STATES), name=op.f("ck_service_area_status_changes_state_valid")),
        sa.CheckConstraint(_in("from_status", STATUSES), name=op.f("ck_service_area_status_changes_from_status_valid")),
        sa.CheckConstraint(_in("to_status", STATUSES), name=op.f("ck_service_area_status_changes_to_status_valid")),
        sa.CheckConstraint("length(trim(reason)) > 0", name=op.f("ck_service_area_status_changes_reason_not_blank")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by",
                           name=op.f("ck_service_area_status_changes_two_different_people")),
        sa.CheckConstraint("kind <> 'emergency_suspension' OR confirm_by IS NOT NULL",
                           name=op.f("ck_service_area_status_changes_suspension_has_deadline")),
        sa.CheckConstraint("kind <> 'unblock_instant' OR (owner_confirmation_ref IS NOT NULL AND length(trim(owner_confirmation_ref)) > 0)",
                           name=op.f("ck_service_area_status_changes_unblock_has_owner_confirmation")),
        sa.ForeignKeyConstraint(["pincode"], ["service_area_pincodes.pincode"],
                                name=op.f("fk_service_area_status_changes_pincode_service_area_pincodes"),
                                ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_service_area_status_changes")),
    )
    op.create_index("uq_service_area_status_changes_open", "service_area_status_changes", ["pincode", "product"],
                    unique=True, postgresql_where=sa.text("state IN ('pending', 'unconfirmed')"),
                    sqlite_where=sa.text("state IN ('pending', 'unconfirmed')"))
    op.create_index("ix_service_area_status_changes_state", "service_area_status_changes", ["state"])

    op.create_table(
        AUDIT_TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_type", sa.String(24), nullable=False),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("product", sa.String(16), nullable=True),
        sa.Column("from_status", sa.String(16), nullable=True),
        sa.Column("to_status", sa.String(16), nullable=True),
        sa.Column("change_id", sa.Integer(), nullable=True),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        _ts("created_at"),
        sa.CheckConstraint(_in("event_type", EVENTS), name=op.f("ck_service_area_audit_events_event_type_valid")),
        sa.CheckConstraint("product IS NULL OR " + _in("product", PRODUCTS),
                           name=op.f("ck_service_area_audit_events_product_valid")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_service_area_audit_events")),
    )
    op.create_index("ix_service_area_audit_events_pincode_id", AUDIT_TABLE, ["pincode", "id"])
    _append_only(AUDIT_TABLE)


def _refuse_if_data() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0027 is refused: service-area data cannot be checked offline.")
    bind = op.get_bind()
    found = {t: n for t in TABLES if (n := bind.execute(sa.text(f"SELECT COUNT(*) FROM {t}")).scalar_one())}
    if found:
        listed = ", ".join(f"{n} row(s) in {t}" for t, n in found.items())
        raise RuntimeError(f"Refusing to downgrade 0027: {listed} would be lost (service-area statuses and audit).")


def downgrade() -> None:
    _refuse_if_data()  # first: a refusal changes nothing
    _drop_append_only(AUDIT_TABLE)
    op.drop_table(AUDIT_TABLE)
    op.drop_table("service_area_status_changes")  # its indexes go with it
    op.drop_table("service_area_pincodes")
