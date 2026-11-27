"""Phase 2.4C: a re-clean chain — the original job, its follow-up, a
follow-up of that follow-up after a repeated failure, and so on. Each
follow-up names its parent (`jobs.re_clean_of_job_id`) and the parent's
quality issue it answers (`jobs.re_clean_issue_id`).

The root (the customer's original booking) is derived by walking validated
parent links (D25); nothing stores it. Links are only ever created from an
existing parent and never point at the job itself, so chains are acyclic by
construction; the walk still refuses a missing parent, a link whose issue is
not the parent's, a cycle or a chain deeper than `MAX_CHAIN_DEPTH` (a
defensive guard against corrupted data, not a business cap: D20).

`after_quality_decision` is the follow-up's part of a quality decision, in
the decision's own transaction (`app/jobs/completion.record_quality_decision`):

- passed: every still-unresolved (OPEN / IN_PROGRESS) issue the chain
  answered becomes RESOLVED, and the root records `re_clean_resolved`;
- failed: the root records `re_clean_failed` naming the follow-up's new
  issue. Nothing else happens: Operations decide what follows (D15)."""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.completion_models import QualityIssue
from app.jobs.enums import QualityIssueStatus
from app.jobs.events import JobActor, JobEventType, record_job_event
from app.jobs.models import Job

MAX_CHAIN_DEPTH = 50
UNRESOLVED_ISSUE_STATUSES = (QualityIssueStatus.OPEN.value, QualityIssueStatus.IN_PROGRESS.value)


def _broken(job_id: str) -> ApiError:
    return ApiError(ErrorCode.INTERNAL, "This job's re-clean links are inconsistent.",
                    details={"job_id": job_id})


def ancestors(db: Session, job: Job) -> list[Job]:
    """The job's parents, nearest first; empty for a job that is not a
    follow-up. 500 for links that are not a valid chain."""
    chain: list[Job] = []
    seen = {job.id}
    current = job
    while current.re_clean_of_job_id is not None:
        if len(chain) >= MAX_CHAIN_DEPTH:
            raise _broken(job.id)
        parent = db.get(Job, current.re_clean_of_job_id)
        issue = db.get(QualityIssue, current.re_clean_issue_id) if current.re_clean_issue_id else None
        if parent is None or parent.id in seen or issue is None or issue.job_id != parent.id:
            raise _broken(job.id)
        chain.append(parent)
        seen.add(parent.id)
        current = parent
    return chain


def follow_ups_by_parent(db: Session, job_ids: list[str]) -> dict[str, list[str]]:
    """The follow-up jobs created from each of `job_ids`, oldest first, in one query."""
    if not job_ids:
        return {}
    rows = db.execute(select(Job.re_clean_of_job_id, Job.id).where(Job.re_clean_of_job_id.in_(job_ids))
                      .order_by(Job.created_at, Job.id)).all()
    result: dict[str, list[str]] = {}
    for parent_id, child_id in rows:
        result.setdefault(parent_id, []).append(child_id)
    return result


def root_of(db: Session, job: Job) -> Job:
    chain = ancestors(db, job)
    return chain[-1] if chain else job


def after_quality_decision(db: Session, job: Job, *, passed: bool, new_issue: QualityIssue | None,
                           actor: JobActor, now: datetime) -> None:
    """No-op for a job that is not a follow-up."""
    if job.re_clean_of_job_id is None:
        return
    chain = ancestors(db, job)
    root = chain[-1]
    if not passed:
        record_job_event(db, job_id=root.id, event_type=JobEventType.RE_CLEAN_FAILED, actor=actor, now=now,
                         metadata={"follow_up_job_id": job.id, "issue_id": new_issue.id if new_issue else None})
        return

    # The issue each link of the chain answered (the root answers none).
    answered = [link.re_clean_issue_id for link in (job, *chain[:-1]) if link.re_clean_issue_id]
    issues = db.scalars(select(QualityIssue).where(QualityIssue.id.in_(answered))
                        .with_for_update().execution_options(populate_existing=True)).all()
    resolved = []
    for issue in sorted(issues, key=lambda row: answered.index(row.id)):
        if issue.status not in UNRESOLVED_ISSUE_STATUSES:
            continue  # already resolved or closed: left as it is
        moved = db.execute(
            update(QualityIssue)
            .where(QualityIssue.id == issue.id, QualityIssue.status == issue.status)
            .values(status=QualityIssueStatus.RESOLVED.value, resolved_at=now,
                    resolution_note=f"Re-cleaned by job {job.id}.", updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount  # type: ignore[attr-defined]
        if moved != 1:
            raise ApiError(ErrorCode.CONFLICT, "A quality issue was changed by another request. Please refresh.")
        resolved.append(issue.id)
    record_job_event(db, job_id=root.id, event_type=JobEventType.RE_CLEAN_RESOLVED, actor=actor, now=now,
                     metadata={"follow_up_job_id": job.id, "resolved_issue_ids": resolved})
