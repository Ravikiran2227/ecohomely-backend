"""T2 - G4 consent erasure guard and two-person payout holds (handover v1.25 10I). Additive only.

- `consent_erasure_requests` (new): a Compliance officer asks to erase one subject's consent rows, a DIFFERENT CM or SA
  decides. Decided once (PostgreSQL: UPDATE only while pending; DELETE and TRUNCATE refused).
- `consent_records` (PostgreSQL): a DELETE is admitted only for the subject of an APPROVED erasure request named by the
  transaction (`SET LOCAL ecohomely.consent_erasure = '<id>'`, done by `app.consent.erasure`); TRUNCATE is refused.
  The 0030 trigger still refuses every UPDATE. SQLite (development only) has no session setting: the application path
  is the only delete there.
- `payout_hold_proposals` (new): an FO proposes a payout hold, a DIFFERENT FA approves (the hold is then placed).
  Decided once, like the erasure requests.

Downgrade is refused while either new table has a row, and always offline.

Revision ID: 0041_t2_consent_erasure_holds
Revises: 0040_t_support_tickets
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0041_t2_consent_erasure_holds"
down_revision: Union[str, None] = "0040_t_support_tickets"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ERASURES = "consent_erasure_requests"
HOLDS = "payout_hold_proposals"
CONSENT = "consent_records"
ERASURE_FUNCTION = "consent_records_erasure_only"
DECIDED_ONCE_FUNCTION = "t2_decided_once"
SETTING = "ecohomely.consent_erasure"


def _postgres() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        ERASURES,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("subject_type", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("reason_code", sa.String(100), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("requested_by", sa.String(128), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.String(500), nullable=True),
        sa.Column("erased_count", sa.Integer(), nullable=True),
        sa.CheckConstraint("subject_type IN ('customer', 'worker')",
                           name=op.f("ck_consent_erasure_requests_subject_type_valid")),
        sa.CheckConstraint("state IN ('pending', 'approved', 'rejected')",
                           name=op.f("ck_consent_erasure_requests_state_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> requested_by",
                           name=op.f("ck_consent_erasure_requests_two_different_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_at IS NULL)",
                           name=op.f("ck_consent_erasure_requests_decision_recorded")),
        sa.CheckConstraint("length(trim(reason_code)) > 0", name=op.f("ck_consent_erasure_requests_reason_not_blank")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_consent_erasure_requests")),
    )
    op.create_index("uq_consent_erasure_requests_pending", ERASURES, ["subject_type", "subject_id"], unique=True,
                    postgresql_where=sa.text("state = 'pending'"), sqlite_where=sa.text("state = 'pending'"))
    op.create_table(
        HOLDS,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("worker_id", sa.String(64), sa.ForeignKey("workers.id", ondelete="RESTRICT",
                                                            name=op.f("fk_payout_hold_proposals_worker_id_workers")),
                  nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("proposed_by", sa.String(128), nullable=False),
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.String(500), nullable=True),
        sa.Column("hold_id", sa.Integer(), sa.ForeignKey("payout_holds.id", ondelete="RESTRICT",
                                                         name=op.f("fk_payout_hold_proposals_hold_id_payout_holds")),
                  nullable=True),
        sa.CheckConstraint("state IN ('pending', 'approved', 'rejected')",
                           name=op.f("ck_payout_hold_proposals_state_valid")),
        sa.CheckConstraint("reason IN ('bank_changed', 'mpin_changed', 'other')",
                           name=op.f("ck_payout_hold_proposals_reason_valid")),
        sa.CheckConstraint("decided_by IS NULL OR decided_by <> proposed_by",
                           name=op.f("ck_payout_hold_proposals_two_different_people")),
        sa.CheckConstraint("(state = 'pending') = (decided_at IS NULL)",
                           name=op.f("ck_payout_hold_proposals_decision_recorded")),
        sa.CheckConstraint("(state = 'approved') = (hold_id IS NOT NULL)",
                           name=op.f("ck_payout_hold_proposals_approved_iff_hold")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payout_hold_proposals")),
    )
    op.create_index("uq_payout_hold_proposals_pending", HOLDS, ["worker_id"], unique=True,
                    postgresql_where=sa.text("state = 'pending'"), sqlite_where=sa.text("state = 'pending'"))
    if not _postgres():
        return
    op.execute(f"""
CREATE OR REPLACE FUNCTION {ERASURE_FUNCTION}() RETURNS trigger AS $$
DECLARE request text := current_setting('{SETTING}', true);
BEGIN
  IF TG_OP = 'TRUNCATE' THEN
    RAISE EXCEPTION '{CONSENT} cannot be truncated (G4: deletes only through an approved two-person erasure)';
  END IF;
  IF request IS NULL OR request !~ '^[0-9]+$' OR NOT EXISTS (
       SELECT 1 FROM {ERASURES} r WHERE r.id = request::integer AND r.state = 'approved'
         AND r.subject_type = OLD.subject_type AND r.subject_id = OLD.subject_id) THEN
    RAISE EXCEPTION '{CONSENT} rows are deleted only through an approved two-person erasure of that subject (G4)';
  END IF;
  RETURN OLD;
END $$ LANGUAGE plpgsql""")
    op.execute(f"CREATE TRIGGER trg_{CONSENT}_erasure_only BEFORE DELETE ON {CONSENT} "
               f"FOR EACH ROW EXECUTE FUNCTION {ERASURE_FUNCTION}()")
    op.execute(f"CREATE TRIGGER trg_{CONSENT}_no_truncate BEFORE TRUNCATE ON {CONSENT} "
               f"FOR EACH STATEMENT EXECUTE FUNCTION {ERASURE_FUNCTION}()")
    op.execute(f"""
CREATE OR REPLACE FUNCTION {DECIDED_ONCE_FUNCTION}() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.state = 'pending' THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION '% is decided once and never deleted (%)', TG_TABLE_NAME, TG_OP;
END $$ LANGUAGE plpgsql""")
    for table in (ERASURES, HOLDS):
        op.execute(f"CREATE TRIGGER trg_{table}_decided_once BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {DECIDED_ONCE_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {DECIDED_ONCE_FUNCTION}()")


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0041 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    found = {name: bind.execute(sa.text(f"SELECT COUNT(*) FROM {name}")).scalar_one() for name in (ERASURES, HOLDS)}
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0041: " + ", ".join(f"{v} rows in {k}" for k, v in found.items())
                           + " would be lost (two-person decisions).")
    if _postgres():
        for table in (ERASURES, HOLDS):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_decided_once ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {DECIDED_ONCE_FUNCTION}()")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{CONSENT}_no_truncate ON {CONSENT}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{CONSENT}_erasure_only ON {CONSENT}")
        op.execute(f"DROP FUNCTION IF EXISTS {ERASURE_FUNCTION}()")
    op.drop_index("uq_payout_hold_proposals_pending", table_name=HOLDS)
    op.drop_table(HOLDS)
    op.drop_index("uq_consent_erasure_requests_pending", table_name=ERASURES)
    op.drop_table(ERASURES)
