"""Instant Cycle 3: automated dispatch and offer expiry.

One sweep (`python -m app.autodispatch.ops run`), each job in its own
transaction, oldest scheduled first:
1. jobs with a due PENDING offer (or a stale unassigned OFFERED job) are
   reconciled by the EXISTING `DispatchService.reconcile` (offer → expired,
   job → READY_FOR_DISPATCH, event `dispatch_reopened`);
2. every unassigned READY_FOR_DISPATCH job with no pending offer and fewer
   than `max_attempts` offers/no-candidate attempts is offered to the
   TOP-RANKED candidate by the EXISTING `DispatchService.offer_job` (all its
   rules: eligibility, availability, the capacity lock, territory, schedule,
   previously-offered workers excluded, the Cycle 2 payment gate);
3. each outcome is one append-only `dispatch_attempts` row.

Nothing else changes: manual Operations dispatch keeps working alongside."""

from datetime import datetime, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.autodispatch.models import AttemptOutcome, DispatchAttempt
from app.core.errors import ApiError
from app.dispatch.service import DispatchService
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.offers.models import JobOffer, OfferStatus

AUTO_DISPATCHER = "auto-dispatch"
# Only offers made count towards INSTANT_AUTO_DISPATCH_MAX_ATTEMPTS: a job with
# no candidate is retried every run (a worker may become available) but is
# recorded once per streak, not once per run.
COUNTED = (AttemptOutcome.OFFERED.value,)


def due_reconciliations(db: Session, now: datetime, limit: int) -> list[str]:
    """Jobs with a PENDING offer past its expiry (lazy expiry made eager)."""
    return list(db.scalars(select(JobOffer.job_id).where(
        JobOffer.status == OfferStatus.PENDING.value, JobOffer.expires_at <= now)
        .group_by(JobOffer.job_id).order_by(func.min(JobOffer.expires_at)).limit(limit)))


def dispatchable_jobs(db: Session, limit: int) -> list[str]:
    no_pending = ~exists().where(JobOffer.job_id == Job.id, JobOffer.status == OfferStatus.PENDING.value)
    return list(db.scalars(select(Job.id).where(
        Job.status == JobStatus.READY_FOR_DISPATCH.value, Job.assigned_worker_id.is_(None), no_pending)
        .order_by(Job.scheduled_at, Job.id).limit(limit)))


def attempts_so_far(db: Session, job_id: str) -> int:
    return db.scalar(select(func.count()).select_from(DispatchAttempt).where(
        DispatchAttempt.job_id == job_id, DispatchAttempt.outcome.in_(COUNTED))) or 0


def _last(db: Session, job_id: str) -> DispatchAttempt | None:
    return db.scalar(select(DispatchAttempt).where(DispatchAttempt.job_id == job_id)
                     .order_by(DispatchAttempt.id.desc()).limit(1))


def _record_once(db: Session, run_id: str, job_id: str, outcome: AttemptOutcome, now: datetime, reason: str) -> None:
    """No row when the job's latest attempt already says the same thing."""
    last = _last(db, job_id)
    if last is None or last.outcome != outcome.value or last.reason != reason:
        _record(db, run_id, job_id, outcome, now, reason=reason)


def _record(db: Session, run_id: str, job_id: str, outcome: AttemptOutcome, now: datetime, *,
            worker_id: str | None = None, offer_id: str | None = None, reason: str | None = None) -> None:
    db.add(DispatchAttempt(run_id=run_id, job_id=job_id, outcome=outcome.value, worker_id=worker_id,
                           offer_id=offer_id, reason=reason, created_at=now))
    db.flush()


def reconcile_one(db: Session, job_id: str, now: datetime) -> bool:
    job = db.get(Job, job_id)
    return job is not None and DispatchService(db, now).reconcile(job)


def dispatch_one(db: Session, run_id: str, job_id: str, now: datetime, *, offer_ttl: timedelta,
                 max_attempts: int, onboarding_rules: bool = False, conflict_buffer: timedelta | None = None,
                 team_min_active_members: int = 1) -> str:
    """Offers the job to its top-ranked candidate; returns the outcome."""
    if attempts_so_far(db, job_id) >= max_attempts:
        # Left for Operations (alert `dispatch_attempts_exhausted`); recorded once.
        _record_once(db, run_id, job_id, AttemptOutcome.SKIPPED, now, "attempt_limit")
        return "attempt_limit"
    try:
        _job, offer, chosen = DispatchService(db, now, onboarding_rules=onboarding_rules,
                                              conflict_buffer=conflict_buffer,
                                              team_min_active_members=team_min_active_members).offer_job(
            job_id, valid_for=offer_ttl, requested_by=AUTO_DISPATCHER)
    except ApiError as exc:
        details = exc.details if isinstance(exc.details, dict) else {}
        db.rollback()  # nothing was written by the refused offer; start the audit row clean
        if details.get("reason") == "no_candidate_available":
            _record_once(db, run_id, job_id, AttemptOutcome.NO_CANDIDATE, now, "no_candidate_available")
            return AttemptOutcome.NO_CANDIDATE.value
        reason = str(details.get("reason") or "not_dispatchable")[:64]
        _record_once(db, run_id, job_id, AttemptOutcome.SKIPPED, now, reason)
        return AttemptOutcome.SKIPPED.value
    _record(db, run_id, job_id, AttemptOutcome.OFFERED, now, worker_id=chosen.worker_id, offer_id=offer.id)
    return AttemptOutcome.OFFERED.value


def attempts(db: Session, *, job_id: str | None, outcome: AttemptOutcome | None, limit: int,
             offset: int) -> tuple[list[DispatchAttempt], int]:
    query = select(DispatchAttempt)
    if job_id is not None:
        query = query.where(DispatchAttempt.job_id == job_id)
    if outcome is not None:
        query = query.where(DispatchAttempt.outcome == outcome.value)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(DispatchAttempt.id.desc()).limit(limit).offset(offset))
    return list(rows), total
