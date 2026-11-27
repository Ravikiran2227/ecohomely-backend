"""Append-only audit tables enforced by the database (Phase 2.9A). No data change.

The application only ever INSERTs into these tables; until now that was a
code convention only (Phase 2.8E, R3). Database triggers now refuse any
UPDATE or DELETE of their rows — from the API, a maintenance command, an
ad-hoc SQL session or a bug alike:

- `job_events`            job history (Module 24)
- `evidence_access_log`   evidence upload outcomes and signed-read audit (2.5B/2.6)
- `incident_notes`        incident notes (2.8C)
- `incident_events`       incident history (2.8C)
- `scope_change_events`   scope-change history (2.8D)

PostgreSQL: one trigger function, a row-level BEFORE UPDATE OR DELETE
trigger per table, and a statement-level BEFORE TRUNCATE trigger. SQLite:
BEFORE UPDATE / BEFORE DELETE triggers (SQLite has no TRUNCATE). A refused
change raises an integrity error and the whole transaction rolls back.

Not blocked: INSERT; dropping a table (an earlier revision's downgrade);
this revision's own downgrade, which drops the triggers. No retention or
deletion of these rows is approved or implemented today; an approved
retention job will need its own reviewed migration (e.g. a dedicated
SECURITY DEFINER function or a scoped bypass), never a silent UPDATE.

Revision ID: 0023_append_only_audit
Revises: 0022_scope_changes
Create Date: 2026-10-16
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0023_append_only_audit"
down_revision: Union[str, None] = "0022_scope_changes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
TABLES = ("job_events", "evidence_access_log", "incident_notes", "incident_events", "scope_change_events")
PG_FUNCTION = "ecohomely_refuse_audit_change"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    if _is_postgresql():
        op.execute(f"""
            CREATE OR REPLACE FUNCTION {PG_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
                    USING ERRCODE = 'restrict_violation';
            END;
            $$
        """)
        for table in TABLES:
            op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                       f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
            op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                       f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
        return
    for table in TABLES:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                       f"BEGIN SELECT RAISE(ABORT, '{table} is append-only: {action} is not allowed'); END")


def downgrade() -> None:
    if _is_postgresql():
        for table in TABLES:
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {PG_FUNCTION}()")
        return
    for table in TABLES:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_{action}")
