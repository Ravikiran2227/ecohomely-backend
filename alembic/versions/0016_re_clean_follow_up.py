"""Re-clean follow-up jobs (Phase 2.4C).

- `jobs.re_clean_of_job_id`: the job a follow-up re-clean re-cleans (its
  parent); `jobs.re_clean_issue_id`: the parent's quality issue it answers.
  Both NULL for every existing and ordinary job, set together, never a link
  to the job itself; an issue produces at most one follow-up, ever (partial
  unique index — idempotency and concurrent duplicates).
- `job_events.event_type` also allows `re_clean_created`, `re_clean_failed`
  and `re_clean_resolved` (no status change).

No backfill: nothing is invented for existing jobs.

Downgrade limitation: follow-up jobs and the re-clean events cannot be
represented under 0015, and removing them would delete jobs or rewrite the
append-only job history. The downgrade therefore refuses while any follow-up
job or re-clean event exists. There is deliberately no discard switch; the
operational rollback is `RE_CLEAN_WORKFLOW_ENABLED=false`. Offline (--sql)
the data can't be checked, so an offline downgrade is refused.

Revision ID: 0016_re_clean_follow_up
Revises: 0015_worker_and_staff_identity
Create Date: 2026-10-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0016_re_clean_follow_up"
down_revision: Union[str, None] = "0015_worker_and_staff_identity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision (0013-0015 did not change the event types).
EVENTS_0015 = (
    "requested", "validated", "dispatch_ready",
    "offered", "accepted", "journey_started", "arrived", "scope_confirmed", "started", "checklist_completed",
    "evidence_submitted", "customer_confirmed", "quality_review_started", "quality_passed",
    "quality_failed", "offer_rejected", "customer_declined", "dispatch_reopened",
)
RE_CLEAN_EVENTS = ("re_clean_created", "re_clean_failed", "re_clean_resolved")
EVENTS_0016 = (*EVENTS_0015, *RE_CLEAN_EVENTS)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set_event_types(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("job_events") as batch:
        batch.drop_constraint(op.f("ck_job_events_type_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_job_events_type_valid"), _in("event_type", values))


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("re_clean_of_job_id", sa.String(64), nullable=True))
        batch.add_column(sa.Column("re_clean_issue_id", sa.String(64), nullable=True))
        batch.create_foreign_key(op.f("fk_jobs_re_clean_of_job_id_jobs"), "jobs",
                                 ["re_clean_of_job_id"], ["id"], ondelete="RESTRICT")
        batch.create_foreign_key(op.f("fk_jobs_re_clean_issue_id_quality_issues"), "quality_issues",
                                 ["re_clean_issue_id"], ["id"], ondelete="RESTRICT")
        batch.create_check_constraint(op.f("ck_jobs_re_clean_link_complete"),
                                      "(re_clean_of_job_id IS NULL) = (re_clean_issue_id IS NULL)")
        batch.create_check_constraint(op.f("ck_jobs_re_clean_not_self"),
                                      "re_clean_of_job_id IS NULL OR re_clean_of_job_id <> id")
    op.create_index(
        "uq_jobs_re_clean_issue_id", "jobs", ["re_clean_issue_id"], unique=True,
        postgresql_where=sa.text("re_clean_issue_id IS NOT NULL"),
        sqlite_where=sa.text("re_clean_issue_id IS NOT NULL"),
    )
    op.create_index("ix_jobs_re_clean_of_job_id", "jobs", ["re_clean_of_job_id"])
    _set_event_types(EVENTS_0016)


def _refuse_if_re_clean_data() -> None:
    """Follow-ups and re-clean events are never dropped: refused before any change."""
    if context.is_offline_mode():
        raise RuntimeError("Offline downgrade of 0016 is refused: re-clean data cannot be checked offline.")
    bind = op.get_bind()
    follow_ups = bind.execute(sa.text("SELECT COUNT(*) FROM jobs WHERE re_clean_of_job_id IS NOT NULL")).scalar_one()
    events = bind.execute(sa.text(f"SELECT COUNT(*) FROM job_events WHERE {_in('event_type', RE_CLEAN_EVENTS)}")
                          ).scalar_one()
    if follow_ups or events:
        raise RuntimeError(
            f"Refusing to downgrade 0016: {follow_ups} follow-up re-clean job(s) and {events} re-clean event(s) "
            f"cannot be stored under 0015, and removing them would delete jobs or rewrite append-only history. "
            f"Disable the workflow (RE_CLEAN_WORKFLOW_ENABLED=false) instead."
        )


def downgrade() -> None:
    _refuse_if_re_clean_data()  # first: a refusal changes nothing
    _set_event_types(EVENTS_0015)
    op.drop_index("ix_jobs_re_clean_of_job_id", table_name="jobs")
    op.drop_index("uq_jobs_re_clean_issue_id", table_name="jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint(op.f("ck_jobs_re_clean_not_self"), type_="check")
        batch.drop_constraint(op.f("ck_jobs_re_clean_link_complete"), type_="check")
        batch.drop_constraint(op.f("fk_jobs_re_clean_issue_id_quality_issues"), type_="foreignkey")
        batch.drop_constraint(op.f("fk_jobs_re_clean_of_job_id_jobs"), type_="foreignkey")
        batch.drop_column("re_clean_issue_id")
        batch.drop_column("re_clean_of_job_id")
