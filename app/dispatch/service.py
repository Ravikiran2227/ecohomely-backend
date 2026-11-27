"""Dispatch foundation (Module 25): "which workers can receive this job,
in what order", and offering the job to one of them.

Composes — never merges — the separate concepts:

  eligibility   app/eligibility/service.py   (skill + approved qualification)
  availability  app/availability/service.py  (current status)
  capacity      app/availability/service.py  (max vs derived workload)
  ranking       app/dispatch/ranking.py      (replaceable ordering)
  assignment    offer_job                    (one JobOffer, existing lifecycle)

Each candidate keeps every result plus explicit exclusion reasons. There is
no automatic retry, reassignment, fan-out or background work: an offer is
created only when `offer_job` is called, for one worker.

Re-dispatch (Module 29): a rejected or expired offer puts the job back to
READY_FOR_DISPATCH (`app/offers/service.py`); the next `offer_job` call
offers it to the next candidate. Workers whose offer for THIS job was
rejected or expired are excluded (`previously_offered`, derived from the
job's offer history — no other job is affected). One call, one offer.

Territory (Module 30): a job with a `territory_id` only goes to workers
covering it (active assignment, active territory) — `territory_not_covered`
otherwise. A filter, never a ranking input; a job without a territory is
not filtered (legacy/dev jobs keep their behaviour).

Schedule (Module 36): a worker not scheduled to work at the job's
`scheduled_at` (the job's authoritative service time) is excluded
(`scheduled_off`), as decided by `app/schedule/service.is_scheduled_for` —
the single schedule evaluator. A filter only: not availability, capacity,
eligibility or territory, and never a ranking input. Evaluated only when a
service time is given (`find_candidates` always gives the job's); the
job-less territory coverage queries (Modules 31-33) give none, so they are
not schedule-filtered.

Service window (Module 37): the schedule is checked over the job's whole
expected window [scheduled_at, scheduled_at + estimated_duration_minutes)
via `app/schedule/service.window_coverage` (same blocks, one read per
worker). Not scheduled at the start: `scheduled_off` (unchanged);
scheduled at the start but the window is not continuously covered:
`schedule_insufficient`. A window crossing the IST date is never covered
(no overnight schedule semantics).

Decision context (Module 48): `dispatch_context` is the read-only twin of
`preview` for the Management App — the same job guard (`is_dispatchable`)
and the same candidate evaluation and ranking, but without `reconcile`, so
it never expires, reopens, locks or records anything. `preview` and
`offer_job` are unchanged.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.auth.identity import WorkforceType
from app.availability.service import AvailabilityResult, CapacityResult, availability_for, capacity_for
from app.core.errors import ApiError, ErrorCode
from app.dispatch.ranking import Ranker, foundation_rank
from app.eligibility.service import EligibilityResult, eligibility_for
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM
from app.jobs.models import Job
from app.jobs.transitions import compare_and_set, load_job
from app.offers.models import JobOffer, OfferStatus
from app.offers.service import OFFER_EXPIRED, OFFER_REJECTED, expire_due_offers_for_job, reopen_for_dispatch
from app.schedule.service import window_coverage
from app.territories.service import coverage_for
from app.workers.lock import lock_worker, worker_lock  # noqa: F401 (worker_lock re-exported)
from app.workers.models import Worker

# Offers that closed without the worker taking the job.
_CLOSED_UNACCEPTED = (OfferStatus.REJECTED.value, OfferStatus.EXPIRED.value)


class ExclusionReason(StrEnum):
    WORKER_INACTIVE = "worker_inactive"
    WORKFORCE_TYPE_NOT_REQUESTED = "workforce_type_not_requested"
    NOT_ELIGIBLE = "not_eligible"
    SKILL_INACTIVE = "skill_inactive"
    TRAINING_REQUIRED = "training_required"
    AVAILABILITY_NOT_SET = "availability_not_set"
    UNAVAILABLE = "unavailable"  # UNAVAILABLE or ON_BREAK
    CAPACITY_NOT_SET = "capacity_not_set"
    AT_CAPACITY = "at_capacity"
    # Already offered THIS job and rejected it or let it expire (Module 29).
    PREVIOUSLY_OFFERED = "previously_offered"
    # The job has a territory the worker doesn't cover (Module 30).
    TERRITORY_NOT_COVERED = "territory_not_covered"
    # Not scheduled to work at the job's service time (Module 36).
    SCHEDULED_OFF = "scheduled_off"
    # Scheduled at the start, but the job's whole expected window is not
    # continuously covered (Module 37).
    SCHEDULE_INSUFFICIENT = "schedule_insufficient"
    # T-M3 (handover 10H; only with `onboarding_rules`, i.e. INSTANT_GATES_ENFORCED): the job's service pincode is not
    # among the pincodes Operations approved for this partner (E-03).
    PINCODE_NOT_APPROVED = "pincode_not_approved"
    # T-M2b (contract E-50, only with `onboarding_rules`): no valid trial or subscription; blocks NEW offers only.
    SUBSCRIPTION_INACTIVE = "subscription_inactive"
    # S1-T2 (OD-R1-7): the partner holds another job within 60 minutes of this one, and one of them is scheduled.
    SCHEDULE_CONFLICT = "schedule_conflict"
    # S1-T3 (only with `onboarding_rules`): the partner's team is not active (owner inactive or too few active members);
    # blocks NEW offers only, for every person of that team.
    TEAM_INACTIVE = "team_inactive"


_ELIGIBILITY_EXCLUSION = {
    "not_eligible": ExclusionReason.NOT_ELIGIBLE,
    "inactive": ExclusionReason.SKILL_INACTIVE,
    "training_required": ExclusionReason.TRAINING_REQUIRED,
}


def _readiness_exclusions(availability: AvailabilityResult, capacity: CapacityResult) -> list[ExclusionReason]:
    """Availability and capacity reasons (Module 26), in evaluation order.
    Missing operational data is never treated as "available"."""
    reasons = []
    if not availability.is_set:
        reasons.append(ExclusionReason.AVAILABILITY_NOT_SET)
    elif not availability.is_available:
        reasons.append(ExclusionReason.UNAVAILABLE)
    if not capacity.is_set:
        reasons.append(ExclusionReason.CAPACITY_NOT_SET)
    elif not capacity.has_capacity:
        reasons.append(ExclusionReason.AT_CAPACITY)
    return reasons


@dataclass
class Candidate:
    worker_id: str
    workforce_type: WorkforceType
    worker_active: bool
    eligibility: EligibilityResult
    availability: AvailabilityResult
    capacity: CapacityResult
    # None: the job has no territory, so none is required.
    territory_covered: bool | None = None
    # None: no service window was given, so the schedule was not evaluated.
    scheduled: bool | None = None  # at the window's start
    schedule_covers_window: bool | None = None
    exclusion_reasons: list[ExclusionReason] = field(default_factory=list)
    rank: int = 0

    @property
    def current_workload(self) -> int:
        return self.capacity.current_workload


NOT_DISPATCHABLE_MESSAGE = "This job is not available for dispatch."


def is_dispatchable(job: Job, pending_offers: Sequence[JobOffer]) -> bool:
    """The one job-level dispatch guard: READY_FOR_DISPATCH, unassigned and
    with no PENDING offer. `load_dispatchable_job` applies it after
    `reconcile`; `dispatch_context` applies it read-only. (`offer_job`
    re-checks the same three conditions at the write.)"""
    return (job.status == JobStatus.READY_FOR_DISPATCH.value and job.assigned_worker_id is None
            and not pending_offers)


@dataclass
class DispatchContext:
    """Module 48: the read-only result of `DispatchService.dispatch_context`."""

    job: Job
    dispatchable: bool
    pending_offers: list[JobOffer]  # as stored, due ones included
    due_offer_ids: set[str]  # pending offers past `expires_at`, not yet expired
    reconciliation_pending: bool
    # None: the job is not dispatchable, so (like `preview`) no candidate is evaluated.
    candidates: list[Candidate] | None


class DispatchService:
    def __init__(self, db: Session, now: datetime, ranker: Ranker = foundation_rank, *,
                 onboarding_rules: bool = False, conflict_buffer: timedelta | None = None,
                 team_min_active_members: int = 1) -> None:
        self.db = db
        self.now = now
        self.ranker = ranker
        # INSTANT_GATES_ENFORCED: approved-pincode and subscription rules for a job (T-M2b / T-M3).
        self.onboarding_rules = onboarding_rules
        # S1-T2 follow-up: INSTANT_SCHEDULE_CONFLICT_BUFFER_MINUTES (None = the default, 60 minutes).
        self.conflict_buffer = conflict_buffer
        self.team_min_active_members = team_min_active_members  # S1-T3: TEAM_MIN_ACTIVE_MEMBERS

    @classmethod
    def from_settings(cls, db: Session, now: datetime, settings: Any) -> "DispatchService":
        """The routes' service: INSTANT_GATES_ENFORCED and INSTANT_SCHEDULE_CONFLICT_BUFFER_MINUTES of these settings."""
        minutes = settings.instant_schedule_conflict_buffer_minutes
        return cls(db, now, onboarding_rules=settings.instant_gates_enforced,
                   conflict_buffer=timedelta(minutes=minutes),
                   team_min_active_members=settings.team_min_active_members)

    # --- Job ----------------------------------------------------------------

    def reconcile(self, job: Job) -> bool:
        """Applies what the server clock and offer history already decided:
        the job's due PENDING offers expire, and an unassigned OFFERED job
        whose offers are all closed unaccepted goes back to
        READY_FOR_DISPATCH. Committed on its own when it changed anything,
        so it holds even if no offer can be made now. Returns whether it did."""
        changed = bool(expire_due_offers_for_job(self.db, job.id, self.now))
        if job.status == JobStatus.OFFERED.value and job.assigned_worker_id is None:
            # e.g. an offer rejected before reassignment existed
            last_closed = self._last_closed_unaccepted(job)
            if last_closed is not None:
                reason = OFFER_REJECTED if last_closed.status == OfferStatus.REJECTED.value else OFFER_EXPIRED
                changed = reopen_for_dispatch(self.db, last_closed, reason, self.now) or changed
        if changed:
            self.db.commit()
        return changed

    def load_dispatchable_job(self, job_id: str) -> Job:
        """404 unknown; after `reconcile`, 409 unless READY_FOR_DISPATCH,
        unassigned and with no pending offer (anything else is a job already
        in someone's hands, or one whose current offer is still live)."""
        job = load_job(self.db, job_id)
        self.reconcile(job)
        if not is_dispatchable(job, self._pending_offers(job)):
            raise ApiError(ErrorCode.CONFLICT, NOT_DISPATCHABLE_MESSAGE, details={"current_status": job.status})
        return job

    def _last_closed_unaccepted(self, job: Job) -> JobOffer | None:
        return self.db.scalar(
            select(JobOffer).where(JobOffer.job_id == job.id, JobOffer.status.in_(_CLOSED_UNACCEPTED))
            .order_by(JobOffer.updated_at.desc(), JobOffer.offered_at.desc()).limit(1))

    def _pending_offers(self, job: Job) -> list[JobOffer]:
        """The job's PENDING offers as stored (due ones included: only
        `reconcile` expires them)."""
        return list(self.db.scalars(select(JobOffer).where(
            JobOffer.job_id == job.id, JobOffer.status == OfferStatus.PENDING.value)
            .order_by(JobOffer.offered_at, JobOffer.id)))

    # --- Read-only decision context (Module 48) -------------------------------

    def dispatch_context(self, job_id: str, workforce_type: WorkforceType | None = None) -> "DispatchContext":
        """What `preview` would decide for the job, WITHOUT `reconcile`: the
        same job guard (`is_dispatchable`) on the job as stored, and — only
        when it passes — the same `find_candidates` + `rank_candidates`.
        SELECT only: no lazy expiry, no reopening, no lock, no event, no
        offer. When `reconcile` has work pending (a due PENDING offer, or a
        stale OFFERED job it would reopen) the stored decision may differ
        from what the next dispatch write decides; that is reported as
        `reconciliation_pending`, never applied. 404 for an unknown job."""
        job = load_job(self.db, job_id)
        pending = self._pending_offers(job)
        # The offers `expire_due_offers_for_job` would expire (its exact condition).
        due = set(self.db.scalars(select(JobOffer.id).where(
            JobOffer.job_id == job.id, JobOffer.status == OfferStatus.PENDING.value, JobOffer.expires_at <= self.now)))
        stale_offered = (job.status == JobStatus.OFFERED.value and job.assigned_worker_id is None
                         and all(o.id in due for o in pending) and self._last_closed_unaccepted(job) is not None)
        dispatchable = is_dispatchable(job, pending)
        candidates = self.rank_candidates(self.find_candidates(job, workforce_type)) if dispatchable else None
        return DispatchContext(job=job, dispatchable=dispatchable, pending_offers=pending, due_offer_ids=due,
                               reconciliation_pending=bool(due) or stale_offered, candidates=candidates)

    # --- Candidates -----------------------------------------------------------

    def find_candidates(self, job: Job, workforce_type: WorkforceType | None = None) -> list[Candidate]:
        """Every worker, with each concept evaluated separately and the
        reasons that exclude them (if any). Read-only."""
        previously_offered = set(self.db.scalars(select(JobOffer.worker_id).where(
            JobOffer.job_id == job.id, JobOffer.status.in_(_CLOSED_UNACCEPTED))))
        window = (job.scheduled_at, job.scheduled_at + timedelta(minutes=job.estimated_duration_minutes))
        candidates = self.evaluate_candidates(job.service_category, job.territory_id, workforce_type,
                                              previously_offered, service_window=window,
                                              service_pincode=job.service_pincode)
        from app.offers.service import SCHEDULE_CONFLICT_BUFFER, schedule_conflicts  # offers imports this module

        # S1-T2: never offer a job the partner could not accept (the same buffer as the accept check).
        buffer = SCHEDULE_CONFLICT_BUFFER if self.conflict_buffer is None else self.conflict_buffer  # 0 is a value
        clashes = schedule_conflicts(self.db, job, buffer=buffer)
        for candidate in candidates:
            if candidate.worker_id in clashes:
                candidate.exclusion_reasons.append(ExclusionReason.SCHEDULE_CONFLICT)
        return candidates

    def evaluate_candidates(
        self,
        service_category: str,
        territory_id: str | None,
        workforce_type: WorkforceType | None = None,
        previously_offered: Collection[str] = frozenset(),
        *,
        service_window: tuple[datetime, datetime] | None = None,
        service_pincode: str | None = None,
    ) -> list[Candidate]:
        """`find_candidates` without a job: the same per-worker evaluation
        for a service (+ territory, + service window [start, end) when
        given). Also used by the territory coverage query (Module 31).
        Read-only."""
        workers = list(self.db.scalars(select(Worker).order_by(Worker.id)))
        ids = [w.id for w in workers]
        eligibility = eligibility_for(self.db, ids, service_category)
        availability = availability_for(self.db, ids)
        capacity = capacity_for(self.db, ids, self.now)
        coverage = coverage_for(self.db, ids, territory_id) if territory_id is not None else {}
        approved: dict[str, set[str]] = {}
        subscribed: set[str] = set()
        inactive_team: set[str] = set()
        if self.onboarding_rules:
            from app.gates.pincodes import WorkerServicePincode
            from app.gates.service import workers_with_valid_subscription

            if service_pincode is not None:
                for worker_id, pincode in self.db.execute(select(WorkerServicePincode.worker_id,
                                                                 WorkerServicePincode.pincode)):
                    approved.setdefault(worker_id, set()).add(pincode)
            subscribed = workers_with_valid_subscription(self.db, workers, self.now)
            from app.teams.service import workers_in_inactive_teams

            inactive_team = workers_in_inactive_teams(self.db, workers, self.team_min_active_members)

        candidates = []
        for worker in workers:
            candidate = Candidate(
                worker_id=worker.id, workforce_type=WorkforceType(worker.workforce_type),
                worker_active=worker.active, eligibility=eligibility[worker.id],
                availability=availability[worker.id], capacity=capacity[worker.id],
                territory_covered=coverage.get(worker.id),
            )
            if service_window is not None:
                schedule = window_coverage(self.db, worker.id, *service_window)
                candidate.scheduled = schedule.scheduled_at_start
                candidate.schedule_covers_window = schedule.covers_window
            reasons = candidate.exclusion_reasons
            if not worker.active:
                reasons.append(ExclusionReason.WORKER_INACTIVE)
            if workforce_type is not None and candidate.workforce_type != workforce_type:
                reasons.append(ExclusionReason.WORKFORCE_TYPE_NOT_REQUESTED)
            if worker.id in previously_offered:
                reasons.append(ExclusionReason.PREVIOUSLY_OFFERED)
            if candidate.territory_covered is False:
                reasons.append(ExclusionReason.TERRITORY_NOT_COVERED)
            if self.onboarding_rules:
                if service_pincode is not None and service_pincode not in approved.get(worker.id, ()):
                    reasons.append(ExclusionReason.PINCODE_NOT_APPROVED)
                if worker.id not in subscribed:
                    reasons.append(ExclusionReason.SUBSCRIPTION_INACTIVE)
                if worker.id in inactive_team:
                    reasons.append(ExclusionReason.TEAM_INACTIVE)
            if not candidate.eligibility.is_eligible:
                reasons.append(_ELIGIBILITY_EXCLUSION[candidate.eligibility.status.value])
            reasons.extend(_readiness_exclusions(candidate.availability, candidate.capacity))
            if candidate.scheduled is False:
                reasons.append(ExclusionReason.SCHEDULED_OFF)
            elif candidate.schedule_covers_window is False:
                reasons.append(ExclusionReason.SCHEDULE_INSUFFICIENT)
            candidates.append(candidate)
        return candidates

    def rank_candidates(self, candidates: Sequence[Candidate]) -> list[Candidate]:
        ranked = self.ranker(candidates)
        for position, candidate in enumerate(ranked, start=1):
            candidate.rank = position
        return ranked

    def preview(self, job_id: str, workforce_type: WorkforceType | None = None) -> tuple[Job, list[Candidate]]:
        job = self.load_dispatchable_job(job_id)
        return job, self.rank_candidates(self.find_candidates(job, workforce_type))

    # --- Assignment -----------------------------------------------------------

    def offer_job(
        self,
        job_id: str,
        *,
        valid_for: timedelta,
        worker_id: str | None = None,
        workforce_type: WorkforceType | None = None,
        requested_by: str | None = None,
    ) -> tuple[Job, JobOffer, Candidate]:
        """Offers the job to `worker_id`, or to the top-ranked dispatchable
        candidate if none is given: READY_FOR_DISPATCH -> OFFERED (guarded,
        with its job event) plus one PENDING offer, in one transaction. The
        job is not assigned until the worker accepts (Module 22).

        Only ever called explicitly by operations (Module 44): nothing
        dispatches a job because it is READY_FOR_DISPATCH. The guard
        re-checks, at the write, everything `load_dispatchable_job` checked
        (status, unassigned, no pending offer), so a concurrent dispatch or
        offer is a 409 with nothing written.

        Module 45: candidate evaluation is advisory for the worker side too.
        Before any write, `require_capacity` locks the selected worker and
        re-checks their availability and capacity; failing it is the same
        409 `exclusion_reasons` as selecting an excluded worker, nothing is
        written and no other worker is tried."""
        job, ranked = self.preview(job_id, workforce_type)
        if worker_id is None:
            chosen = next((c for c in ranked if not c.exclusion_reasons), None)
            if chosen is None:
                # Nothing is written: the job stays READY_FOR_DISPATCH.
                raise ApiError(ErrorCode.CONFLICT, "No eligible, available worker with capacity for this job.",
                               details={"reason": "no_candidate_available",
                                        "previously_offered": sorted(
                                            c.worker_id for c in ranked
                                            if ExclusionReason.PREVIOUSLY_OFFERED in c.exclusion_reasons)})
        else:
            chosen = next((c for c in ranked if c.worker_id == worker_id), None)
            if chosen is None:
                raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
            if chosen.exclusion_reasons:
                raise ApiError(ErrorCode.CONFLICT, "This worker cannot receive this job.",
                               details={"exclusion_reasons": [r.value for r in chosen.exclusion_reasons]})

        self.require_capacity(chosen.worker_id)
        offer = JobOffer(
            id=f"offer-{uuid4().hex}", job_id=job.id, worker_id=chosen.worker_id, offered_at=self.now,
            expires_at=self.now + valid_for, status=OfferStatus.PENDING.value, priority=job.priority,
        )
        compare_and_set(
            self.db, job, expected=JobStatus.READY_FOR_DISPATCH, target=JobStatus.OFFERED, now=self.now,
            actor=SYSTEM,
            where=[Job.assigned_worker_id.is_(None),
                   ~exists().where(JobOffer.job_id == Job.id, JobOffer.status == OfferStatus.PENDING.value)],
            metadata={"offer_id": offer.id, "worker_id": chosen.worker_id, "requested_by": requested_by},
            conflict_message="This job is not available for dispatch.",
        )
        self.db.add(offer)
        self.db.flush()
        return job, offer, chosen

    def assign_directly(self, job_id: str, worker_id: str, *, requested_by: str, reason_code: str,
                        workforce_type: WorkforceType | None = None) -> tuple[Job, Candidate]:
        """T-M2 (E-93 "Assign directly"): staff assign a queued job to ONE partner without an offer:
        READY_FOR_DISPATCH -> ASSIGNED (guarded, with its `assigned` job event), the partner stays to accept it
        (ASSIGNED -> ACCEPTED, the pre-assigned path) or staff release it (`app/jobs/release.py`). Everything an
        offer needs applies: the job must be dispatchable (unassigned, no pending offer, advance captured through the
        payment gate), and the partner must be an eligible, available candidate with capacity (the same exclusion
        reasons as an offer; the capacity is re-checked under the worker lock). Nothing is written on a refusal."""
        job, ranked = self.preview(job_id, workforce_type)
        chosen = next((c for c in ranked if c.worker_id == worker_id), None)
        if chosen is None:
            raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
        if chosen.exclusion_reasons:
            raise ApiError(ErrorCode.CONFLICT, "This worker cannot receive this job.",
                           details={"reason": "worker_excluded",
                                    "exclusion_reasons": [r.value for r in chosen.exclusion_reasons]})
        self.require_capacity(chosen.worker_id)
        compare_and_set(
            self.db, job, expected=JobStatus.READY_FOR_DISPATCH, target=JobStatus.ASSIGNED, now=self.now,
            actor=SYSTEM, extra={"assigned_worker_id": chosen.worker_id},
            where=[Job.assigned_worker_id.is_(None),
                   ~exists().where(JobOffer.job_id == Job.id, JobOffer.status == OfferStatus.PENDING.value)],
            metadata={"worker_id": chosen.worker_id, "requested_by": requested_by, "reason_code": reason_code,
                      "direct": True},
            conflict_message="This job is not available for assignment.",
        )
        return job, chosen

    def require_capacity(self, worker_id: str) -> None:
        """Module 45, commit-time capacity check: lock the worker's row, then
        re-read their availability and derived workload with the existing
        Module 26 functions. Concurrent dispatches to the same worker, and the
        worker's availability / max-capacity writes, queue on the same lock
        (`app/workers/lock.py`), so this re-check sees everything committed
        before it and nothing can change it before this transaction commits
        (READ COMMITTED: every statement reads the latest committed rows).
        409 `exclusion_reasons` (`at_capacity`, `unavailable`, …) otherwise;
        nothing has been written yet."""
        lock_worker(self.db, worker_id)  # the same lock as availability/capacity writes
        self.db.expire_all()  # evaluation's rows are stale by definition; nothing is pending
        reasons = _readiness_exclusions(availability_for(self.db, [worker_id])[worker_id],
                                        capacity_for(self.db, [worker_id], self.now)[worker_id])
        if reasons:
            raise ApiError(ErrorCode.CONFLICT, "This worker cannot receive this job.",
                           details={"exclusion_reasons": [r.value for r in reasons]})
