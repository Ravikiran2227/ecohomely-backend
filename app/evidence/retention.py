"""Evidence retention policy (approved after Phase 2.5C; read-only).

Verified evidence is kept:

- for a normal job: 180 days (`EVIDENCE_RETENTION_DAYS`, minimum 180) from
  its SUCCESSFUL quality-review resolution (the passed review's decision);
- for a re-clean chain (a job and its follow-ups, `re_clean_of_job_id`):
  180 days from the resolution of the ENTIRE chain — every final job in the
  chain passed review and is completed, and no issue in the chain is open;
  the anchor is the latest passed review in the chain;
- with no deletion at all while any review, quality issue or follow-up in
  the chain is open, or a legal hold covers any job of the chain or its
  customer;
- stuck or unresolved jobs (no successful resolution) are FLAGGED for
  Operations review (`OPERATIONS_REVIEW_REQUIRED`) and never become
  deletable on their own.

The job's last-update time is deliberately NOT an anchor. Nothing in the
backend deletes evidence: this module only REPORTS blockers for the future
retention workflow (after review). An empty list means "no blocker found",
never "delete now"."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.evidence.models import EvidenceLegalHold, EvidenceUpload, UploadStatus
from app.jobs.completion_models import QualityIssue, QualityReview
from app.jobs.enums import JobStatus, QualityIssueStatus, QualityReviewStatus
from app.jobs.models import Job

OPEN_ISSUE_STATUSES = (QualityIssueStatus.OPEN.value, QualityIssueStatus.ASSIGNED.value,
                       QualityIssueStatus.IN_PROGRESS.value)


class RetentionBlocker(StrEnum):
    NOT_VERIFIED_EVIDENCE = "not_verified_evidence"
    OPERATIONS_REVIEW_REQUIRED = "operations_review_required"  # no successful resolution: flag, never delete
    REVIEW_OPEN = "review_open"                                # a pending quality review in the chain
    QUALITY_ISSUE_OPEN = "quality_issue_open"
    FOLLOW_UP_OPEN = "follow_up_open"                          # a re-clean follow-up in the chain is not completed
    LEGAL_HOLD_ACTIVE = "legal_hold_active"                    # on a job of the chain or on its customer
    WITHIN_RETENTION_PERIOD = "within_retention_period"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def chain_jobs(db: Session, job: Job) -> list[Job]:
    """The job's whole re-clean chain: up to its root, then every follow-up."""
    root, seen = job, {job.id}
    while root.re_clean_of_job_id is not None and root.re_clean_of_job_id not in seen:
        parent = db.get(Job, root.re_clean_of_job_id)
        if parent is None:
            break
        seen.add(parent.id)
        root = parent
    chain, frontier = [root], [root.id]
    while frontier:
        children = list(db.scalars(select(Job).where(Job.re_clean_of_job_id.in_(frontier))))
        children = [c for c in children if c.id not in {j.id for j in chain}]
        chain.extend(children)
        frontier = [c.id for c in children]
    return chain


def resolution_time(db: Session, chain: list[Job]) -> datetime | None:
    """When the chain was successfully resolved, or None if it is not:
    every final job (no follow-up) completed with a passed review."""
    ids = [j.id for j in chain]
    parents = {j.re_clean_of_job_id for j in chain if j.re_clean_of_job_id is not None}
    reviews = {r.job_id: r for r in db.scalars(select(QualityReview).where(QualityReview.job_id.in_(ids)))}
    finals = [j for j in chain if j.id not in parents]
    for final in finals:
        review = reviews.get(final.id)
        if (final.status != JobStatus.COMPLETED.value or review is None
                or review.status != QualityReviewStatus.PASSED.value or review.reviewed_at is None):
            return None
    passed = [_aware(r.reviewed_at) for r in reviews.values()
              if r.status == QualityReviewStatus.PASSED.value and r.reviewed_at is not None]
    return max(passed) if passed else None


def deletion_blockers(db: Session, upload: EvidenceUpload, *, now: datetime,
                      retention_days: int) -> list[RetentionBlocker]:
    if upload.status != UploadStatus.VERIFIED.value or upload.verified_at is None:
        return [RetentionBlocker.NOT_VERIFIED_EVIDENCE]
    job = db.get(Job, upload.job_id)
    assert job is not None  # FK RESTRICT
    chain = chain_jobs(db, job)
    ids = [j.id for j in chain]
    blockers: list[RetentionBlocker] = []

    resolved_at = resolution_time(db, chain)
    if resolved_at is None:
        blockers.append(RetentionBlocker.OPERATIONS_REVIEW_REQUIRED)
    if db.scalar(select(QualityReview.id).where(QualityReview.job_id.in_(ids),
                                                QualityReview.status == QualityReviewStatus.PENDING.value)
                 .limit(1)):
        blockers.append(RetentionBlocker.REVIEW_OPEN)
    if db.scalar(select(QualityIssue.id).where(QualityIssue.job_id.in_(ids),
                                               QualityIssue.status.in_(OPEN_ISSUE_STATUSES)).limit(1)):
        blockers.append(RetentionBlocker.QUALITY_ISSUE_OPEN)
    if any(j.re_clean_of_job_id is not None and j.status != JobStatus.COMPLETED.value for j in chain):
        blockers.append(RetentionBlocker.FOLLOW_UP_OPEN)
    scope = [EvidenceLegalHold.job_id.in_(ids)]
    customers = sorted({j.customer_id for j in chain if j.customer_id is not None})
    if customers:
        scope.append(EvidenceLegalHold.customer_id.in_(customers))
    if db.scalar(select(EvidenceLegalHold.id).where(EvidenceLegalHold.released_at.is_(None), or_(*scope)).limit(1)):
        blockers.append(RetentionBlocker.LEGAL_HOLD_ACTIVE)
    if resolved_at is not None and now < resolved_at + timedelta(days=retention_days):
        blockers.append(RetentionBlocker.WITHIN_RETENTION_PERIOD)
    return blockers


def needs_operations_review(blockers: list[RetentionBlocker]) -> bool:
    """Stuck/unresolved evidence: shown to Operations, never deleted automatically."""
    return RetentionBlocker.OPERATIONS_REVIEW_REQUIRED in blockers
