"""T2 - REVIEW_S1 fix request (19 Nov 2026): H1 payout pick-up links, H5 contact-reveal grants and the long-open SOS
alert. Additive only.

- `payout_line_entries` (new, H1): which ledger entry was counted in which payout line, once (primary key = the entry);
  `late` marks an entry picked up by a later close because it landed in an already-closed week. Append-only
  (PostgreSQL: UPDATE, DELETE and TRUNCATE refused; SQLite: UPDATE and DELETE refused). Backfill: every entry of a
  closed week is linked to that week's line of its worker. The backfill first checks, per closed week and worker, that
  the line's `earned_minor` equals the sum of the entries; if any group differs (or has no line), the upgrade STOPS and
  changes nothing: which entries were paid cannot be told apart, so a person must reconcile first (money).
- `contact_reveal_grants` (new, H5): one row per reveal grant (staff member, job, party, reason, optional SOS, start,
  expiry). No phone number is stored.
- `sos_alerts.open_too_long_alerted_at` (new nullable column, H5): when the ops head was alerted that the SOS was
  still not closed 2 hours after it was raised.

Downgrade is refused while a grant or a pick-up link exists or an SOS carries the long-open mark, and always offline.

Revision ID: 0043_t2_review1_fixes
Revises: 0042_t_scheduled_bookings
Create Date: 2026-11-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0043_t2_review1_fixes"
down_revision: Union[str, None] = "0042_t_scheduled_bookings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LINKS = "payout_line_entries"
GRANTS = "contact_reveal_grants"
ALERTS = "sos_alerts"
COLUMN = "open_too_long_alerted_at"
PG_FUNCTION = "payout_line_entries_append_only"

MISMATCHES = """
SELECT COUNT(*) FROM (
  SELECT e.week, e.worker_id, SUM(e.fee_minor) AS earned
  FROM earning_entries e JOIN payout_week_closures c ON c.week = e.week
  GROUP BY e.week, e.worker_id) g
LEFT JOIN payout_lines l ON l.week = g.week AND l.worker_id = g.worker_id
WHERE l.id IS NULL OR l.earned_minor <> g.earned"""

BACKFILL = f"""
INSERT INTO {LINKS} (entry_id, line_id, late)
SELECT e.id, l.id, FALSE
FROM earning_entries e
JOIN payout_week_closures c ON c.week = e.week
JOIN payout_lines l ON l.week = e.week AND l.worker_id = e.worker_id"""


def _postgres() -> bool:
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    if not context.is_offline_mode():
        bad = op.get_bind().execute(sa.text(MISMATCHES)).scalar_one()
        if bad:
            raise RuntimeError(f"Refusing to upgrade to 0043: {bad} closed week/worker group(s) have ledger entries that "
                               "do not add up to their payout line (H1 race or manual data). Reconcile them first; "
                               "nothing was changed.")
    op.create_table(
        LINKS,
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("earning_entries.id", ondelete="RESTRICT",
                                                          name=op.f("fk_payout_line_entries_entry_id_earning_entries")),
                  nullable=False),
        sa.Column("line_id", sa.Integer(), sa.ForeignKey("payout_lines.id", ondelete="RESTRICT",
                                                         name=op.f("fk_payout_line_entries_line_id_payout_lines")),
                  nullable=False),
        sa.Column("late", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("entry_id", name=op.f("pk_payout_line_entries")),
    )
    op.create_index("ix_payout_line_entries_line", LINKS, ["line_id"])
    op.execute(BACKFILL)
    if _postgres():
        op.execute(f"CREATE OR REPLACE FUNCTION {PG_FUNCTION}() RETURNS trigger AS $$ BEGIN "
                   f"RAISE EXCEPTION '{LINKS} is append-only: % is not allowed', TG_OP; END; $$ LANGUAGE plpgsql")
        op.execute(f"CREATE TRIGGER trg_{LINKS}_append_only BEFORE UPDATE OR DELETE ON {LINKS} "
                   f"FOR EACH ROW EXECUTE FUNCTION {PG_FUNCTION}()")
        op.execute(f"CREATE TRIGGER trg_{LINKS}_no_truncate BEFORE TRUNCATE ON {LINKS} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {PG_FUNCTION}()")
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER trg_{LINKS}_no_{action.lower()} BEFORE {action} ON {LINKS} "
                       f"BEGIN SELECT RAISE(ABORT, '{LINKS} is append-only: {action} is not allowed'); END")

    op.create_table(
        GRANTS,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey("jobs.id", ondelete="RESTRICT",
                                                         name=op.f("fk_contact_reveal_grants_job_id_jobs")),
                  nullable=False),
        sa.Column("party", sa.String(16), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("reason_code", sa.String(500), nullable=False),
        sa.Column("sos_id", sa.Integer(), sa.ForeignKey("sos_alerts.id", ondelete="RESTRICT",
                                                        name=op.f("fk_contact_reveal_grants_sos_id_sos_alerts")),
                  nullable=True),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("party IN ('customer', 'partner')", name=op.f("ck_contact_reveal_grants_party_valid")),
        sa.CheckConstraint("expires_at >= granted_at", name=op.f("ck_contact_reveal_grants_expires_after_start")),
        sa.CheckConstraint("length(trim(reason_code)) > 0", name=op.f("ck_contact_reveal_grants_reason_not_blank")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contact_reveal_grants")),
    )
    op.create_index("ix_contact_reveal_grants_lookup", GRANTS, ["actor", "job_id", "party", "expires_at"])
    op.create_index("ix_contact_reveal_grants_sos", GRANTS, ["sos_id"])
    op.add_column(ALERTS, sa.Column(COLUMN, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0043 is refused: its data cannot be checked offline.")
    bind = op.get_bind()
    found = {name: bind.execute(sa.text(f"SELECT COUNT(*) FROM {name}")).scalar_one() for name in (LINKS, GRANTS)}
    found[f"{ALERTS}.{COLUMN}"] = bind.execute(sa.text(f"SELECT COUNT(*) FROM {ALERTS} WHERE {COLUMN} IS NOT NULL")
                                               ).scalar_one()
    found = {k: v for k, v in found.items() if v}
    if found:
        raise RuntimeError("Refusing to downgrade 0043: " + ", ".join(f"{v} rows in {k}" for k, v in found.items())
                           + " would be lost (payout pick-up links, reveal grants, SOS alerts).")
    with op.batch_alter_table(ALERTS) as batch:
        batch.drop_column(COLUMN)
    op.drop_index("ix_contact_reveal_grants_sos", table_name=GRANTS)
    op.drop_index("ix_contact_reveal_grants_lookup", table_name=GRANTS)
    op.drop_table(GRANTS)
    if _postgres():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{LINKS}_no_truncate ON {LINKS}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{LINKS}_append_only ON {LINKS}")
        op.execute(f"DROP FUNCTION IF EXISTS {PG_FUNCTION}()")
    else:
        for action in ("update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{LINKS}_no_{action}")
    op.drop_index("ix_payout_line_entries_line", table_name=LINKS)
    op.drop_table(LINKS)
