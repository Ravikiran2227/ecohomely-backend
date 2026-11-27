"""Denied evidence reads and maintenance locks (Phase 2.6). Additive only.

- `evidence_access_log`: one more audit action, `signed_read_denied` (a
  signed read refused to an authenticated principal of the route's role).
- `maintenance_locks`: the lease that keeps two runs of a maintenance
  command (`ops cleanup-raw`) from overlapping.

Nothing is backfilled. Downgrade is refused while any audit row uses the new
action (0018's CHECK could not hold it); offline it can't be checked, so an
offline downgrade is refused. Lock rows are transient and are dropped.

Revision ID: 0019_access_denials_maint_locks
Revises: 0018_evidence_raw_lifecycle
Create Date: 2026-10-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0019_access_denials_maint_locks"
down_revision: Union[str, None] = "0018_evidence_raw_lifecycle"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
AUDIT_ACTIONS_0018 = ("upload_intent_issued", "upload_verified", "upload_rejected", "upload_expired",
                      "signed_read_issued", "completion_failed", "incoming_deleted")
NEW_AUDIT_ACTIONS = ("signed_read_denied",)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    with op.batch_alter_table("evidence_access_log") as batch:
        batch.drop_constraint(op.f("ck_evidence_access_log_action_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_evidence_access_log_action_valid"),
                                      _in("action", AUDIT_ACTIONS_0018 + NEW_AUDIT_ACTIONS))
    op.create_table(
        "maintenance_locks",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("holder", sa.String(64), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_maintenance_locks")),
    )


def _refuse_if_new_audit_rows() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0019 is refused: evidence audit rows cannot be checked offline.")
    found = op.get_bind().execute(sa.text(
        f"SELECT COUNT(*) FROM evidence_access_log WHERE {_in('action', NEW_AUDIT_ACTIONS)}")).scalar_one()
    if found:
        raise RuntimeError(f"Refusing to downgrade 0019: {found} evidence audit row(s) use actions that 0018 "
                           f"cannot store; removing them would lose the audit trail.")


def downgrade() -> None:
    _refuse_if_new_audit_rows()  # first: a refusal changes nothing
    op.drop_table("maintenance_locks")
    with op.batch_alter_table("evidence_access_log") as batch:
        batch.drop_constraint(op.f("ck_evidence_access_log_action_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_evidence_access_log_action_valid"), _in("action", AUDIT_ACTIONS_0018))
