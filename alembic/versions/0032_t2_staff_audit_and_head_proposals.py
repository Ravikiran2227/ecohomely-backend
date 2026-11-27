"""T2-M3 - generic staff audit log and two-person department-head proposals. Additive only.

- `staff_audit_events` (new): append-only audit events of staff actions (contract section 1 "Audit", ADM-AUD-001,
  read by E-126). PostgreSQL: a trigger refuses UPDATE, DELETE and TRUNCATE; SQLite: triggers refuse UPDATE and
  DELETE (as migration 0027 does for the service-area audit).
- `department_head_proposals` (new): SA proposes, a different SA decides (approval kind `staff_role`); the database
  refuses a proposal for oneself and a decision by the proposer or the person concerned; one open proposal per
  person and department.

Downgrade is refused while either table has a row (audit history and decisions would be lost) and always offline.

Revision ID: 0032_t2_staff_audit_heads (alembic_version holds 32 characters; the file name is longer)
Revises: 0031_t2_staff_departments
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0032_t2_staff_audit_heads"
down_revision: Union[str, None] = "0031_t2_staff_departments"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

AUDIT = "staff_audit_events"
PROPOSALS = "department_head_proposals"
PG_FUNCTION = "staff_audit_events_append_only"
DEPARTMENTS = ("D1", "D2", "D3", "D4", "D7", "D9", "D10", "D11", "D12")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        AUDIT,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("actor_roles", sa.String(200), nullable=False),
        sa.Column("subject", sa.String(128), nullable=False),
        sa.Column("department", sa.String(4), nullable=True),
        sa.Column("reason_code", sa.String(500), nullable=True),
        sa.Column("before", sa.JSON(), nullable=True),
        sa.Column("after", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(trim(kind)) > 0", name=op.f("ck_staff_audit_events_kind_not_blank")),
        sa.CheckConstraint("length(trim(actor)) > 0", name=op.f("ck_staff_audit_events_actor_not_blank")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_staff_audit_events")),
    )
    op.create_index("ix_staff_audit_events_created_at", AUDIT, ["created_at", "id"])
    op.create_index("ix_staff_audit_events_actor", AUDIT, ["actor", "id"])
    op.create_index("ix_staff_audit_events_subject", AUDIT, ["subject", "id"])
    if _is_postgresql():
        op.execute(f"CREATE OR REPLACE FUNCTION {PG_FUNCTION}() RETURNS trigger AS $$ BEGIN "
                   f"RAISE EXCEPTION '{AUDIT} is append-only: % is not allowed', TG_OP; END; $$ LANGUAGE plpgsql")
        op.execute(f"CREATE TRIGGER trg_{AUDIT}_append_only BEFORE UPDATE OR DELETE ON {AUDIT} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{AUDIT}_no_truncate BEFORE TRUNCATE ON {AUDIT} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{AUDIT}_no_{action.lower()} BEFORE {action} ON {AUDIT} "
                       f"BEGIN SELECT RAISE(ABORT, '{AUDIT} is append-only: {action} is not allowed'); END")

    op.create_table(
        PROPOSALS,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("staff_id", sa.String(64), sa.ForeignKey(
            "staff_members.id", ondelete="CASCADE", name=op.f("fk_department_head_proposals_staff_id_staff_members")),
            nullable=False),
        sa.Column("department", sa.String(4), nullable=False),
        sa.Column("action", sa.String(8), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason_code", sa.String(500), nullable=False),
        sa.Column("proposed_by", sa.String(64), nullable=False),
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.CheckConstraint(_in("department", DEPARTMENTS), name=op.f("ck_department_head_proposals_department_valid")),
        sa.CheckConstraint(_in("action", ("assign", "remove")), name=op.f("ck_department_head_proposals_action_valid")),
        sa.CheckConstraint(_in("state", ("pending", "approved", "rejected")),
                           name=op.f("ck_department_head_proposals_state_valid")),
        sa.CheckConstraint("length(trim(reason_code)) > 0", name=op.f("ck_department_head_proposals_reason_not_blank")),
        sa.CheckConstraint("staff_id <> proposed_by", name=op.f("ck_department_head_proposals_not_own_proposal")),
        sa.CheckConstraint("decided_by IS NULL OR (decided_by <> proposed_by AND decided_by <> staff_id)",
                           name=op.f("ck_department_head_proposals_two_different_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_by IS NULL)",
                           name=op.f("ck_department_head_proposals_decided_iff_closed")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_department_head_proposals")),
    )
    op.create_index("uq_department_head_proposals_open", PROPOSALS, ["staff_id", "department"], unique=True,
                    postgresql_where=sa.text("state = 'pending'"), sqlite_where=sa.text("state = 'pending'"))
    op.create_index("ix_department_head_proposals_state", PROPOSALS, ["state", "id"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0032 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    found = {name: bind.execute(sa.text(f"SELECT COUNT(*) FROM {name}")).scalar_one() for name in (AUDIT, PROPOSALS)}
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0032: " + ", ".join(f"{v} rows in {k}" for k, v in found.items())
                           + " would be lost (the audit log is append-only).")
    op.drop_index("ix_department_head_proposals_state", table_name=PROPOSALS)
    op.drop_index("uq_department_head_proposals_open", table_name=PROPOSALS)
    op.drop_table(PROPOSALS)
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{AUDIT}_no_truncate ON {AUDIT}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{AUDIT}_append_only ON {AUDIT}")
        op.execute(f"DROP FUNCTION IF EXISTS {PG_FUNCTION}()")
    else:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{AUDIT}_no_{action}")
    op.drop_index("ix_staff_audit_events_subject", table_name=AUDIT)
    op.drop_index("ix_staff_audit_events_actor", table_name=AUDIT)
    op.drop_index("ix_staff_audit_events_created_at", table_name=AUDIT)
    op.drop_table(AUDIT)
