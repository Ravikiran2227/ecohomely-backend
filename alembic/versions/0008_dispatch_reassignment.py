"""Dispatch reassignment (Module 29): the `dispatch_reopened` job event
(OFFERED -> READY_FOR_DISPATCH) and at most one pending offer per job.

Downgrade limitation: `dispatch_reopened` events cannot be stored under
0007 and have no valid 0007 equivalent. The downgrade refuses while any
exist, unless run with `-x discard_dispatch_reopened_events=true`, which
deletes them (see `_discard_reopened_events_or_refuse`).

Revision ID: 0008_dispatch_reassignment
Revises: 0007_training_assessment
Create Date: 2026-10-08
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "0008_dispatch_reassignment"
down_revision: Union[str, None] = "0007_training_assessment"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen at this revision.
EVENTS_0006 = (
    "offered", "accepted", "journey_started", "arrived", "scope_confirmed", "started", "checklist_completed",
    "evidence_submitted", "customer_confirmed", "quality_review_started", "quality_passed",
    "quality_failed", "offer_rejected", "customer_declined",
)
EVENTS_0008 = (*EVENTS_0006, "dispatch_reopened")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _set_event_types(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("job_events") as batch:
        batch.drop_constraint(op.f("ck_job_events_type_valid"), type_="check")
        batch.create_check_constraint(op.f("ck_job_events_type_valid"), _in("event_type", values))


def _cancel_duplicate_pending_offers() -> None:
    """Data written before this revision may hold several PENDING offers for
    one job, which the new index forbids. Per job, exactly one stays PENDING
    and the rest become CANCELLED — an existing offer status, the only one
    that needs no worker response. Rows are never deleted and no existing
    job event is touched, so the history stays. Deterministically kept:
      1. the offer to the job's assigned worker, if any (a pre-assigned job
         can only be accepted by that worker, Module 22), then
      2. the earliest `offered_at` (the first live offer), then
      3. the lowest id.
    Not reversed by downgrade. One set-based statement, so it renders for
    offline (--sql) migrations too."""
    o_pref = "CASE WHEN job_offers.worker_id = j.assigned_worker_id THEN 0 ELSE 1 END"
    p_pref = "CASE WHEN p.worker_id = j.assigned_worker_id THEN 0 ELSE 1 END"
    op.execute(
        "UPDATE job_offers SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP "
        "WHERE status = 'pending' AND EXISTS ("
        " SELECT 1 FROM job_offers p JOIN jobs j ON j.id = p.job_id"
        " WHERE p.job_id = job_offers.job_id AND p.status = 'pending' AND p.id <> job_offers.id"
        f" AND ({p_pref} < {o_pref}"
        f"  OR ({p_pref} = {o_pref} AND (p.offered_at < job_offers.offered_at"
        "   OR (p.offered_at = job_offers.offered_at AND p.id < job_offers.id)))))"
    )


def upgrade() -> None:
    _set_event_types(EVENTS_0008)
    _cancel_duplicate_pending_offers()
    op.create_index(
        "uq_job_offers_job_id_pending", "job_offers", ["job_id"], unique=True,
        postgresql_where=sa.text("status = 'pending'"), sqlite_where=sa.text("status = 'pending'"),
    )


# `alembic -x discard_dispatch_reopened_events=true downgrade ...`
DISCARD_FLAG = "discard_dispatch_reopened_events"


def _discard_reopened_events_or_refuse() -> None:
    """`dispatch_reopened` events cannot survive a downgrade: the 0007 check
    constraint does not allow the type, and no 0007 type means "the job went
    back to dispatch" — `offer_rejected` changes no status and would
    mislabel every expiry (and duplicate the real `offer_rejected` event of
    a rejection); every other type records a forward step. Remapping would
    falsify the trail, and no new type is invented for 0007.

    So audit rows are never removed silently. Without the flag:
      online  — refused before any change if such events exist;
      offline — no DELETE is emitted, so applying the SQL fails on the
                0007 check constraint if such events exist.
    With the flag, they are deleted (explicitly destructive; back up
    `job_events` first). Everything else in the trail is kept."""
    discard = context.get_x_argument(as_dictionary=True).get(DISCARD_FLAG, "").lower() == "true"
    if not context.is_offline_mode():
        count = op.get_bind().execute(
            sa.text("SELECT COUNT(*) FROM job_events WHERE event_type = 'dispatch_reopened'")).scalar_one()
        if count and not discard:
            raise RuntimeError(
                f"Refusing to downgrade 0008: {count} 'dispatch_reopened' job event(s) cannot be stored under "
                f"the 0007 schema and would be deleted. Back up job_events, then rerun with "
                f"`-x {DISCARD_FLAG}=true` to discard them."
            )
    if discard:
        op.execute("DELETE FROM job_events WHERE event_type = 'dispatch_reopened'")


def downgrade() -> None:
    _discard_reopened_events_or_refuse()  # first: a refusal changes nothing
    op.drop_index("uq_job_offers_job_id_pending", table_name="job_offers")
    _set_event_types(EVENTS_0006)
