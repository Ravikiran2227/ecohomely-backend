"""T-M3 (contract E-90, D4): the rating rules.

- Only a COMPLETED job (quality passed) can be rated (409 `rating_not_allowed`).
- Within `rating_window_days` after completion (409 `rating_window_closed`); the window runs from the `quality_passed`
  job event.
- One rating per job and party (409 `rating_exists`; the first one stays).
- Tags only from the configured list (422 `tag_invalid`); a comment is at most 500 characters.
- Nothing here has an automatic consequence (no suspension, no payout effect)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.ratings.models import JobRating


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def completed_at(db: Session, job: Job) -> datetime | None:
    """When quality passed (the job became COMPLETED); None while the job is not completed."""
    if job.status != JobStatus.COMPLETED.value:
        return None
    when = db.scalar(select(func.max(JobEvent.created_at)).where(JobEvent.job_id == job.id,
                                                                 JobEvent.event_type == "quality_passed"))
    return _aware(when) if when is not None else _aware(job.updated_at)


def window_closes_at(db: Session, job: Job, window_days: int) -> datetime | None:
    done = completed_at(db, job)
    return None if done is None else done + timedelta(days=window_days)


def for_job(db: Session, job_id: str) -> list[JobRating]:
    return list(db.scalars(select(JobRating).where(JobRating.job_id == job_id).order_by(JobRating.party)))


def give(db: Session, job: Job, party: str, rater_id: str, ratee_id: str | None, stars: int, tags: list[str],
         comment: str | None, now: datetime, *, window_days: int, allowed_tags: tuple[str, ...]) -> JobRating:
    closes = window_closes_at(db, job, window_days)
    if closes is None:
        raise ApiError(ErrorCode.CONFLICT, "A job can be rated once it is completed.",
                       details={"reason": "rating_not_allowed", "job_status": job.status})
    if _aware(now) >= closes:
        raise ApiError(ErrorCode.CONFLICT, "The rating window for this job has closed.",
                       details={"reason": "rating_window_closed", "closed_at": closes.isoformat()})
    bad = sorted({t for t in tags if t not in allowed_tags})
    if bad:
        raise ApiError(ErrorCode.VALIDATION, "A tag is not on the list.",
                       details={"reason": "tag_invalid", "tags": bad, "allowed": list(allowed_tags)})
    if db.scalar(select(JobRating.id).where(JobRating.job_id == job.id, JobRating.party == party)) is not None:
        raise ApiError(ErrorCode.CONFLICT, "This job was already rated by you.", details={"reason": "rating_exists"})
    rating = JobRating(id=f"rat-{uuid4().hex}", job_id=job.id, party=party, rater_id=rater_id, ratee_id=ratee_id,
                       stars=stars, tags=sorted(set(tags)) or None, comment=(comment or "").strip() or None,
                       created_at=now)
    try:
        with db.begin_nested():
            db.add(rating)
            db.flush()
    except IntegrityError:  # two simultaneous ratings: the unique (job, party) keeps the first
        raise ApiError(ErrorCode.CONFLICT, "This job was already rated by you.",
                       details={"reason": "rating_exists"}) from None
    return rating


@dataclass(frozen=True)
class Aggregate:
    count: int
    average: float | None


def partner_aggregate(db: Session, worker_id: str) -> Aggregate:
    """The partner's rating as the CUSTOMERS gave it, recomputed from the stored ratings every time (never cached)."""
    from app.ratings.moderation_models import ReviewModeration  # 0049: a hidden review leaves the average (CR-B5)

    hidden = select(ReviewModeration.rating_id).where(ReviewModeration.state == "hidden")
    count, average = db.execute(select(func.count(), func.avg(JobRating.stars)).where(
        JobRating.party == "customer", JobRating.ratee_id == worker_id, JobRating.id.not_in(hidden))).one()
    return Aggregate(count=int(count or 0), average=round(float(average), 2) if average is not None else None)
