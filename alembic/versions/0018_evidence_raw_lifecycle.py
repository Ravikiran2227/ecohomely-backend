"""Evidence raw upload lifecycle (Phase 2.5C). Additive only.

- `evidence_uploads`: `upload_url_expires_at` (latest signed PUT expiry),
  `completion_attempts` (bounded retries, default 0), `last_failure_reason`
  (last transient failure), `incoming_deleted_at` (when the raw holding-area
  object was deleted) and an index for the raw-object cleanup.
- `evidence_access_log`: two more audit actions, `completion_failed` and
  `incoming_deleted`.

Existing rows keep NULL / 0: nothing is backfilled. Downgrade is refused
while any audit row uses a new action (the 0017 CHECK could not hold them);
offline it can't be checked, so an offline downgrade is refused.

Revision ID: 0018_evidence_raw_lifecycle
Revises: 0017_evidence_storage
Create Date: 2026-10-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0018_evidence_raw_lifecycle"
down_revision: Union[str, None] = "0017_evidence_storage"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
AUDIT_ACTIONS_0017 = ("upload_intent_issued", "upload_verified", "upload_rejected", "upload_expired",
                      "signed_read_issued")
NEW_AUDIT_ACTIONS = ("completion_failed", "incoming_deleted")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    with op.batch_alter_table("evidence_uploads") as batch:
        batch.add_column(sa.Column("upload_url_expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("completion_attempts", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("last_failure_reason", sa.String(40), nullable=True))
        batch.add_column(sa.Column("incoming_deleted_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_check_constraint(op.f("ck_evidence_uploads_completion_attempts_non_negative"),
                                      "completion_attempts >= 0")
    op.create_index("ix_evidence_uploads_status_incoming_deleted_at", "evidence_uploads",
                    ["status", "incoming_deleted_at"])
    with op.batch_alter_table("evidence_access_log") as batch:
        batch.drop_constraint(op.f("ck_evidence_access_log_action_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_evidence_access_log_action_valid"),
                                      _in("action", AUDIT_ACTIONS_0017 + NEW_AUDIT_ACTIONS))


def _refuse_if_new_audit_rows() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0018 is refused: evidence audit rows cannot be checked offline.")
    found = op.get_bind().execute(sa.text(
        f"SELECT COUNT(*) FROM evidence_access_log WHERE {_in('action', NEW_AUDIT_ACTIONS)}")).scalar_one()
    if found:
        raise RuntimeError(f"Refusing to downgrade 0018: {found} evidence audit row(s) use actions that 0017 "
                           f"cannot store; removing them would lose the audit trail.")


def downgrade() -> None:
    _refuse_if_new_audit_rows()  # first: a refusal changes nothing
    with op.batch_alter_table("evidence_access_log") as batch:
        batch.drop_constraint(op.f("ck_evidence_access_log_action_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_evidence_access_log_action_valid"), _in("action", AUDIT_ACTIONS_0017))
    op.drop_index("ix_evidence_uploads_status_incoming_deleted_at", table_name="evidence_uploads")
    with op.batch_alter_table("evidence_uploads") as batch:
        batch.drop_constraint(op.f("ck_evidence_uploads_completion_attempts_non_negative"), type_="check")
        batch.drop_column("incoming_deleted_at")
        batch.drop_column("last_failure_reason")
        batch.drop_column("completion_attempts")
        batch.drop_column("upload_url_expires_at")
