"""Offer state changes. Expiry is lazy: it is applied with the server clock
whenever offers are read or acted on, or dispatch is requested — there are
no background timers.

Reassignment (Module 29): when a dispatched job's offer closes without
being accepted (rejected or expired), the job goes back OFFERED ->
READY_FOR_DISPATCH (system actor, `dispatch_reopened` event) in the same
transaction, so dispatch can offer it to the next candidate. Nothing is
offered automatically. Jobs offered to a pre-assigned worker (Module 22)
are not dispatched and keep their existing behaviour.

Acceptance-time schedule validation: accepting ANY offer checks the
worker's CURRENT schedule against the job's whole expected window with
`window_coverage` — for a dispatched offer (its job is unassigned) this
re-checks what dispatch checked at creation (Module 38); for a
pre-assigned offer (Module 22) it is the same rule as the direct job
acceptance (Module 39). Failing it is a 409 with `exclusion_reasons`
(`scheduled_off` / `schedule_insufficient`) and nothing is written: the
offer stays PENDING, the job keeps its status and no event is recorded.
Nothing withdraws, cancels or expires the offer because of a schedule
change.

`require_schedule_covers` is the one acceptance-time schedule rule; the
direct pre-assigned job acceptance (`POST /worker/jobs/{id}/accept`) uses
it too."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, exists, or_, select, update
from sqlalchemy.orm import Session

from app.auth.dependencies import ensure_worker_owns
from app.auth.identity import AuthenticatedWorker
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.events import SYSTEM, JobActor, JobEventType, record_job_event
from app.jobs.models import Job
from app.jobs.transitions import ALLOWED_FROM, compare_and_set, load_job
from app.offers.models import JobOffer, OfferStatus
from app.schedule.service import window_coverage

if TYPE_CHECKING:
    from app.dispatch.service import ExclusionReason

# `dispatch_reopened` reasons
OFFER_REJECTED = "offer_rejected"
OFFER_EXPIRED = "offer_expired"


def reopen_for_dispatch(db: Session, offer: JobOffer, reason: str, now: datetime,
                        requested_by: str | None = None) -> bool:
    """OFFERED -> READY_FOR_DISPATCH for `offer`'s job, when the job is
    unassigned (dispatched, Module 25) and has no other pending offer.
    Guarded compare-and-set: anything else (a pre-assigned job, a job
    already moved on, a lost race) changes nothing and records nothing.
    `requested_by` (Module 53: the operator who asked) is added to the
    event metadata only when given."""
    job = db.get(Job, offer.job_id)
    if job is None or job.status != JobStatus.OFFERED.value or job.assigned_worker_id is not None:
        return False
    no_pending = ~exists().where(JobOffer.job_id == Job.id, JobOffer.status == OfferStatus.PENDING.value)
    metadata = {"offer_id": offer.id, "worker_id": offer.worker_id, "reason": reason}
    if requested_by is not None:
        metadata["requested_by"] = requested_by
    try:
        compare_and_set(
            db, job, expected=JobStatus.OFFERED, target=JobStatus.READY_FOR_DISPATCH, now=now, actor=SYSTEM,
            where=[Job.assigned_worker_id.is_(None), no_pending], metadata=metadata,
        )
    except ApiError:
        return False
    return True


def _expire(db: Session, condition: ColumnElement[bool], now: datetime,
            requested_by: str | None = None) -> list[JobOffer]:
    """PENDING -> EXPIRED for the due offers matching `condition`, each
    guarded on still being PENDING, reopening their jobs for dispatch."""
    due = list(db.scalars(select(JobOffer).where(
        condition, JobOffer.status == OfferStatus.PENDING.value, JobOffer.expires_at <= now)))
    expired = []
    for offer in due:
        moved = db.execute(
            update(JobOffer)
            .where(JobOffer.id == offer.id, JobOffer.status == OfferStatus.PENDING.value)
            .values(status=OfferStatus.EXPIRED.value, response_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount  # type: ignore[attr-defined]
        db.refresh(offer)  # loaded above; don't leave a stale PENDING in the session
        if moved == 1:
            reopen_for_dispatch(db, offer, OFFER_EXPIRED, now, requested_by)
            expired.append(offer)
    db.flush()
    return expired


def expire_due_offers(db: Session, worker_id: str, now: datetime) -> None:
    """PENDING -> EXPIRED for this worker's offers whose expiry has passed."""
    _expire(db, JobOffer.worker_id == worker_id, now)


def expire_due_offers_for_job(db: Session, job_id: str, now: datetime) -> list[JobOffer]:
    """PENDING -> EXPIRED for this job's offers whose expiry has passed."""
    return _expire(db, JobOffer.job_id == job_id, now)


def expire_due_offer(db: Session, offer_id: str, now: datetime, requested_by: str) -> list[JobOffer]:
    """PENDING -> EXPIRED for this one offer if its expiry has passed
    (Module 53). The same expiry, for one offer id."""
    return _expire(db, JobOffer.id == offer_id, now, requested_by)


def load_owned_offer(db: Session, offer_id: str, worker: AuthenticatedWorker, now: datetime) -> JobOffer:
    offer = db.get(JobOffer, offer_id)
    if offer is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Offer not found.")
    ensure_worker_owns(worker, offer.worker_id)
    expire_due_offers(db, worker.worker_id, now)
    db.refresh(offer)
    return offer


def _require_pending(db: Session, offer: JobOffer) -> None:
    if offer.status == OfferStatus.EXPIRED.value:
        db.commit()  # keep the server-side expiry even though we refuse
        raise ApiError(ErrorCode.CONFLICT, "This offer has expired.",
                       details={"offer_status": offer.status})
    if offer.status != OfferStatus.PENDING.value:
        raise ApiError(ErrorCode.CONFLICT, f"This offer is already {offer.status}.",
                       details={"offer_status": offer.status})


def schedule_exclusion(db: Session, job: Job, worker_id: str) -> "ExclusionReason | None":
    """The worker's CURRENT schedule against the job's expected window
    [scheduled_at, scheduled_at + estimated_duration_minutes): None when
    covered, else `scheduled_off` / `schedule_insufficient`. The one window
    and reason rule, shared by acceptance (Modules 38/39) and the
    schedule-impact report (Module 40). Writes nothing."""
    from app.dispatch.service import ExclusionReason  # dispatch imports this module

    start = job.scheduled_at
    coverage = window_coverage(db, worker_id, start, start + timedelta(minutes=job.estimated_duration_minutes))
    if not coverage.scheduled_at_start:
        return ExclusionReason.SCHEDULED_OFF
    if not coverage.covers_window:
        return ExclusionReason.SCHEDULE_INSUFFICIENT
    return None


# S1-T2 (OD-R1-7; PROPOSED contract R1 section 1 "partner conflict"): a partner never holds two jobs whose windows come
# closer than this buffer, checked whenever EITHER job of the pair is a SCHEDULED booking (scheduled jobs are accepted
# days ahead; ASAP-only pairs keep the existing capacity rule unchanged). The default; the running value is the setting
# INSTANT_SCHEDULE_CONFLICT_BUFFER_MINUTES (`conflict_buffer(settings)`), passed in by every caller.
SCHEDULE_CONFLICT_BUFFER = timedelta(minutes=60)


def conflict_buffer(settings: object | None) -> timedelta:
    """The clash buffer of these settings (INSTANT_SCHEDULE_CONFLICT_BUFFER_MINUTES); the default without settings."""
    minutes = getattr(settings, "instant_schedule_conflict_buffer_minutes", None)
    return SCHEDULE_CONFLICT_BUFFER if minutes is None else timedelta(minutes=minutes)
HELD_STATUSES = (JobStatus.ASSIGNED.value, JobStatus.ACCEPTED.value, JobStatus.EN_ROUTE.value, JobStatus.ARRIVED.value,
                 JobStatus.SCOPE_CONFIRMED.value, JobStatus.IN_PROGRESS.value, JobStatus.CHECKLIST_COMPLETED.value)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def schedule_conflicts(db: Session, job: Job, worker_ids: list[str] | None = None,
                       buffer: timedelta = SCHEDULE_CONFLICT_BUFFER) -> dict[str, str]:
    """S1-T2: {worker_id: id of a job that worker holds whose window, widened by `buffer` on both sides, overlaps this
    job's window}, for pairs where at least one job is scheduled. One query; writes nothing."""
    start = _utc(job.scheduled_at)
    end = start + timedelta(minutes=job.estimated_duration_minutes)
    query = select(Job.assigned_worker_id, Job.id, Job.scheduled_at, Job.estimated_duration_minutes,
                   Job.booking_timing).where(Job.assigned_worker_id.is_not(None), Job.id != job.id,
                                             Job.status.in_(HELD_STATUSES))
    if worker_ids is not None:
        query = query.where(Job.assigned_worker_id.in_(worker_ids))
    found: dict[str, str] = {}
    for worker_id, other_id, other_start, minutes, timing in db.execute(query.order_by(Job.scheduled_at, Job.id)):
        if job.booking_timing != "scheduled" and timing != "scheduled":
            continue
        other_start = _utc(other_start)
        other_end = other_start + timedelta(minutes=minutes)
        if other_start < end + buffer and start < other_end + buffer:
            found.setdefault(worker_id, other_id)
    return found


def require_schedule_covers(db: Session, job: Job, worker_id: str,
                            buffer: timedelta = SCHEDULE_CONFLICT_BUFFER) -> None:
    """Modules 38/39: 409 unless the worker's current schedule covers the
    job's expected window — the dispatch reasons, the dispatch error shape.
    S1-T2: also 409 `schedule_conflict` when the partner holds another job too close to this one (see above).
    Writes nothing."""
    reason = schedule_exclusion(db, job, worker_id)
    if reason is not None:
        raise ApiError(ErrorCode.CONFLICT, "Your current schedule does not cover this job.",
                       details={"exclusion_reasons": [reason.value]})
    clash = schedule_conflicts(db, job, [worker_id], buffer).get(worker_id)
    if clash is not None:
        minutes = int(buffer.total_seconds() // 60)
        raise ApiError(ErrorCode.CONFLICT, f"This job is too close to another job you hold ({minutes}-minute buffer).",
                       details={"reason": "schedule_conflict", "exclusion_reasons": ["schedule_conflict"],
                                "conflicting_job_id": clash})


def _already_accepted_by(db: Session, offer: JobOffer, worker: AuthenticatedWorker) -> bool:
    """T-M2b (contract E-53): an offer this worker already accepted, with the job theirs, is the SAME result."""
    if offer.status != OfferStatus.ACCEPTED.value:
        return False
    job = db.get(Job, offer.job_id)
    return job is not None and job.assigned_worker_id == worker.worker_id


def accept_offer(db: Session, offer_id: str, worker: AuthenticatedWorker, now: datetime, *,
                 buffer: timedelta = SCHEDULE_CONFLICT_BUFFER) -> JobOffer:
    """T-M2b (E-53, atomic accept): accepting an offer the same partner already accepted answers the same result (200,
    nothing written). Two simultaneous accepts of one offer: the compare-and-set lets exactly one write; the loser reads
    the winner's result and gets the same 200 (a different partner or an expired offer is still 409)."""
    offer = load_owned_offer(db, offer_id, worker, now)
    if _already_accepted_by(db, offer, worker):
        return offer
    try:
        return _accept_pending_offer(db, offer_id, worker, now, buffer)
    except ApiError as exc:
        if exc.code is not ErrorCode.CONFLICT:
            raise
        db.rollback()
        db.expire_all()
        winner = db.get(JobOffer, offer_id)
        if winner is not None and winner.worker_id == worker.worker_id and _already_accepted_by(db, winner, worker):
            return winner
        raise


def _accept_pending_offer(db: Session, offer_id: str, worker: AuthenticatedWorker, now: datetime,
                          buffer: timedelta = SCHEDULE_CONFLICT_BUFFER) -> JobOffer:
    """Accepts the offer AND moves its existing job to ACCEPTED (assigned to
    this worker) in one transaction. Both updates are compare-and-set, so a
    competing acceptance or a job taken by someone else is a 409 and nothing
    is written. No job is ever created here."""
    offer = load_owned_offer(db, offer_id, worker, now)
    _require_pending(db, offer)

    job = db.get(Job, offer.job_id)
    if job is None or JobStatus(job.status) not in ALLOWED_FROM[JobStatus.ACCEPTED]:
        db.rollback()
        raise ApiError(ErrorCode.CONFLICT, "This job is no longer available.")
    # Dispatched (Module 38) and pre-assigned (Module 39) offers alike.
    try:
        require_schedule_covers(db, job, worker.worker_id, buffer)
    except ApiError:
        db.rollback()  # like any refused acceptance: nothing is written
        raise
    try:
        compare_and_set(
            db, job, expected=JobStatus(job.status), target=JobStatus.ACCEPTED, now=now,
            actor=JobActor.worker(worker.worker_id),
            extra={"assigned_worker_id": worker.worker_id},
            where=[or_(Job.assigned_worker_id.is_(None), Job.assigned_worker_id == worker.worker_id)],
            metadata={"offer_id": offer.id},
            conflict_message="This job is no longer available.",
        )
    except ApiError:
        db.rollback()
        raise

    offer_moved = db.execute(
        update(JobOffer)
        .where(JobOffer.id == offer.id, JobOffer.status == OfferStatus.PENDING.value)
        .values(status=OfferStatus.ACCEPTED.value, response_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount  # type: ignore[attr-defined]
    if offer_moved != 1:
        db.rollback()  # undoes the job update too
        raise ApiError(ErrorCode.CONFLICT, "This offer was changed by another request.")

    db.refresh(offer)
    return offer


def reject_offer(
    db: Session, offer_id: str, worker: AuthenticatedWorker, reason: str, now: datetime,
    reason_code: str | None = None,
) -> JobOffer:
    """PENDING -> REJECTED with the reason. A dispatched job goes back to
    READY_FOR_DISPATCH in the same transaction (`reopen_for_dispatch`); it
    is not offered to anyone automatically. A pre-assigned job is left
    untouched."""
    offer = load_owned_offer(db, offer_id, worker, now)
    _require_pending(db, offer)
    return record_rejection(db, offer, reason, JobActor.worker(worker.worker_id), now,
                            {"reason_code": reason_code} if reason_code else None)


def record_rejection(db: Session, offer: JobOffer, reason: str, actor: JobActor, now: datetime,
                     metadata: dict[str, str] | None = None) -> JobOffer:
    """The rejection itself, once the caller has validated it: guarded
    PENDING -> REJECTED (409 if the offer changed meanwhile), one
    `offer_rejected` event by `actor` (offer id, reason, plus `metadata`),
    then `reopen_for_dispatch`. Shared by the worker's rejection and the
    operations schedule-impact action (Module 41)."""
    moved = db.execute(
        update(JobOffer)
        .where(JobOffer.id == offer.id, JobOffer.status == OfferStatus.PENDING.value)
        .values(status=OfferStatus.REJECTED.value, response_at=now, rejection_reason=reason,
                updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        raise ApiError(ErrorCode.CONFLICT, "This offer was changed by another request.")
    record_job_event(db, job_id=offer.job_id, event_type=JobEventType.OFFER_REJECTED, actor=actor, now=now,
                     metadata={"offer_id": offer.id, "reason": reason, **(metadata or {})})
    db.refresh(offer)
    reopen_for_dispatch(db, offer, OFFER_REJECTED, now)
    return offer


# --- Operations rejection of a dispatched offer (Modules 41 / 51) ---------------
#
# The refusal rules of an operations-requested rejection, shared by the
# schedule-impact action (Module 41, `app/schedule/actions.py`) and the
# Operations offer rejection (Module 51). Each returns the 409 to raise, or
# None; none of them writes anything (an offer past `expires_at` is refused
# as expired and left for the existing expiry paths). The rejection itself
# is always `record_rejection`.


def aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # naive values (SQLite) are UTC


def assigned_work_refusal(job_status: str, job_assigned_worker_id: str | None, worker_id: str) -> ApiError | None:
    """Operations rejections apply to DISPATCHED work only: rejecting a
    pre-assigned job's offer alone would leave the job assigned and
    acceptable (Module 22). Releasing pre-assigned work is the separate
    Module 42/43 operation (`app/jobs/release.py`)."""
    if job_assigned_worker_id is None:
        return None
    if job_assigned_worker_id == worker_id and JobStatus(job_status) in ALLOWED_FROM[JobStatus.ACCEPTED]:
        return ApiError(ErrorCode.CONFLICT, "Pre-assigned work has no supported operations action.",
                        details={"work_type": "pre_assigned", "current_status": job_status})
    return ApiError(ErrorCode.CONFLICT, "This job is no longer awaiting this worker's acceptance.",
                    details={"current_status": job_status})


def live_offer_refusal(offer_status: str, past_expiry: bool) -> ApiError | None:
    if offer_status != OfferStatus.PENDING.value:
        return ApiError(ErrorCode.CONFLICT, f"This offer is already {offer_status}.",
                        details={"offer_status": offer_status})
    if past_expiry:
        return ApiError(ErrorCode.CONFLICT, "This offer has expired.",
                        details={"offer_status": OfferStatus.EXPIRED.value})
    return None


def offered_job_refusal(job_status: str) -> ApiError | None:
    if job_status != JobStatus.OFFERED.value:
        return ApiError(ErrorCode.CONFLICT, "This job is no longer available.", details={"current_status": job_status})
    return None


def operations_rejection_refusal(job_status: str, job_assigned_worker_id: str | None, offer_status: str,
                                 offer_worker_id: str, past_expiry: bool) -> ApiError | None:
    """All of the above, in Module 41's order. None: operations may reject."""
    return (assigned_work_refusal(job_status, job_assigned_worker_id, offer_worker_id)
            or live_offer_refusal(offer_status, past_expiry) or offered_job_refusal(job_status))


def reject_dispatched_offer(db: Session, offer_id: str, reason: str, operator_id: str, now: datetime) -> JobOffer:
    """Module 51: operations reject one live PENDING offer of a DISPATCHED
    job. 404 unknown offer; 409 (nothing written) per
    `operations_rejection_refusal`; otherwise exactly the existing rejection
    (`record_rejection`: guarded PENDING -> REJECTED, `offer_rejected` by the
    system actor with `requested_by`, then `reopen_for_dispatch`) in the
    request's one transaction. The job is offered to nobody."""
    offer = db.get(JobOffer, offer_id)
    if offer is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Offer not found.")
    job = load_job(db, offer.job_id)
    refusal = operations_rejection_refusal(job.status, job.assigned_worker_id, offer.status, offer.worker_id,
                                           aware(offer.expires_at) <= now)
    if refusal is not None:
        raise refusal
    return record_rejection(db, offer, reason, SYSTEM, now, metadata={"requested_by": operator_id})


# --- Operations expiry of an overdue dispatched offer (Module 53) ---------------
#
# The existing lazy expiry (`_expire`: guarded PENDING -> EXPIRED, then
# `reopen_for_dispatch` -> `dispatch_reopened` with reason `offer_expired`),
# applied on request to ONE overdue offer of a DISPATCHED job. Same refusal
# helpers as the rejection above; only the expiry-time check is inverted.


def overdue_offer_refusal(offer_status: str, past_expiry: bool) -> ApiError | None:
    if offer_status != OfferStatus.PENDING.value:
        return ApiError(ErrorCode.CONFLICT, f"This offer is already {offer_status}.",
                        details={"offer_status": offer_status})
    if not past_expiry:
        return ApiError(ErrorCode.CONFLICT, "This offer has not expired yet.",
                        details={"offer_status": offer_status})
    return None


def operations_expiry_refusal(job_status: str, job_assigned_worker_id: str | None, offer_status: str,
                              offer_worker_id: str, past_expiry: bool) -> ApiError | None:
    """Module 41's order, with `overdue_offer_refusal` in place of
    `live_offer_refusal`. None: operations may expire it."""
    return (assigned_work_refusal(job_status, job_assigned_worker_id, offer_worker_id)
            or overdue_offer_refusal(offer_status, past_expiry) or offered_job_refusal(job_status))


def expire_dispatched_offer(db: Session, offer_id: str, operator_id: str, now: datetime) -> JobOffer:
    """Module 53: operations expire one overdue PENDING offer of a
    DISPATCHED job. 404 unknown offer; 409 (nothing written) per
    `operations_expiry_refusal`; otherwise exactly the existing expiry
    (`expire_due_offer` -> `_expire`) with `requested_by` on its
    `dispatch_reopened` event. A lost race (the offer or job changed after
    the checks) is a 409 and the caller's transaction rolls back. The job is
    offered to nobody."""
    offer = db.get(JobOffer, offer_id)
    if offer is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Offer not found.")
    job = load_job(db, offer.job_id)
    refusal = operations_expiry_refusal(job.status, job.assigned_worker_id, offer.status, offer.worker_id,
                                        aware(offer.expires_at) <= now)
    if refusal is not None:
        raise refusal
    if not expire_due_offer(db, offer.id, now, operator_id):
        raise ApiError(ErrorCode.CONFLICT, "This offer was changed by another request.")
    db.refresh(job)
    if job.status != JobStatus.READY_FOR_DISPATCH.value:  # `_expire` expired it but the reopen lost a race
        raise ApiError(ErrorCode.CONFLICT, "This job was changed by another request.",
                       details={"current_status": job.status})
    return offer


def list_offers(db: Session, worker_id: str, now: datetime, status: OfferStatus | None) -> list[JobOffer]:
    expire_due_offers(db, worker_id, now)
    query = select(JobOffer).where(JobOffer.worker_id == worker_id)
    if status is not None:
        query = query.where(JobOffer.status == status.value)
    return list(db.scalars(query.order_by(JobOffer.offered_at.desc(), JobOffer.id)).all())

