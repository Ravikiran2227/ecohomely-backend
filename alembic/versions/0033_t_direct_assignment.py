"""T-M2 - the `assigned` job event (E-93 "Assign directly"). One CHECK widened, no data change.

Staff can assign a job that is in the dispatch queue (`ready_for_dispatch`) directly to one partner; the job becomes
`assigned` (a status that already existed, for pre-assigned jobs) and the partner still has to accept. That transition
records a job event of the new type `assigned`, so the `job_events` CHECK on the event type accepts it.

SQLite note (as in 0024): changing a CHECK of `job_events` rebuilds the table, which drops its 0023 append-only
triggers; they are re-created here. PostgreSQL alters the constraint in place and keeps its triggers.

Downgrade is refused while any `assigned` event exists (the audit trail would be lost) and always offline.

Revision ID: 0033_t_direct_assignment
Revises: 0032_t2_staff_audit_heads
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0033_t_direct_assignment"
down_revision: Union[str, None] = "0032_t2_staff_audit_heads"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision: the event types of 0032 and the one this revision adds.
EVENTS_0032 = (
    "requested", "validated", "dispatch_ready", "offered", "accepted", "journey_started", "arrived", "scope_confirmed",
    "started", "checklist_completed", "evidence_submitted", "customer_confirmed", "quality_review_started",
    "quality_passed", "quality_failed", "dispatch_reopened", "offer_rejected", "customer_declined", "re_clean_created",
    "re_clean_failed", "re_clean_resolved", "payment_pending", "payment_captured", "cancelled", "no_show",
)
EVENTS_0033 = (*EVENTS_0032, "assigned")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _is_postgresql() -> bool:
    return op.get_context().dialect.name == "postgresql"


def _sqlite_append_only(table: str) -> None:
    """The 0023 SQLite triggers (idempotent)."""
    for action in ("UPDATE", "DELETE"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_{action.lower()}")
        op.execute(f"CREATE TRIGGER trg_{table}_no_{action.lower()} BEFORE {action} ON {table} "
                   f"BEGIN SELECT RAISE(ABORT, '{table} is append-only: {action} is not allowed'); END")


def _set_event_type_check(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("job_events") as batch:
        batch.drop_constraint(op.f("ck_job_events_type_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_job_events_type_valid"), _in("event_type", values))
    if not _is_postgresql():
        _sqlite_append_only("job_events")


def upgrade() -> None:
    _set_event_type_check(EVENTS_0033)


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0033 is refused: its data cannot be checked offline.")
    count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM job_events WHERE event_type = 'assigned'")).scalar_one()
    if count:
        raise RuntimeError(f"Refusing to downgrade 0033: {count} 'assigned' job event(s) would be lost.")
    _set_event_type_check(EVENTS_0032)
