"""T-M2b (contract S7): travel tracking rules. Tracking exists ONLY while the job is `en_route` (accepted -> en_route ->
arrived): points are accepted only then (E-61), the customer sees a position only then (E-62), the share link works only
until arrival or cancellation (E-63/E-64). The ETA is a server-side MOCK (straight-line distance at a configured speed)."""

import hashlib
import math
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.arrival import meters_between
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.tracking.models import JobLocationPoint, JobShareLink, JobShareView

MAX_POINTS_PER_CALL = 20
MAX_ACTIVE_LINKS_PER_JOB = 5
FUTURE_TOLERANCE = timedelta(seconds=30)
# After en_route the trip is over for tracking purposes; before it, tracking has not started.
ARRIVED_OR_LATER = (JobStatus.ARRIVED, JobStatus.SCOPE_CONFIRMED, JobStatus.IN_PROGRESS, JobStatus.CHECKLIST_COMPLETED,
                    JobStatus.EVIDENCE_SUBMITTED, JobStatus.CUSTOMER_CONFIRMATION, JobStatus.QUALITY_REVIEW,
                    JobStatus.COMPLETED, JobStatus.RE_CLEAN_REQUIRED)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime) -> str:
    return _aware(value).astimezone(UTC).isoformat()


@dataclass(frozen=True)
class RawPoint:
    latitude: float
    longitude: float
    accuracy_m: float | None
    recorded_at: datetime


def _invalid(reason: str, message: str, **details: object) -> ApiError:
    return ApiError(ErrorCode.VALIDATION, message, details={"reason": reason, **details})


def ingest(db: Session, job: Job, worker_id: str, points: list[RawPoint], now: datetime, *, max_age_seconds: int,
           min_interval_seconds: int) -> int:
    """E-61. 409 `not_en_route` (also after arrival or cancellation); 422 `point_invalid`, `point_too_old`; 429 when the
    previous call for this job was less than `min_interval_seconds` ago. Points are de-duplicated by `recorded_at`;
    returns how many NEW points were stored."""
    if job.status != JobStatus.EN_ROUTE.value:
        raise ApiError(ErrorCode.CONFLICT, "Location points are accepted only while you are on the way.",
                       details={"reason": "not_en_route"})
    if not points or len(points) > MAX_POINTS_PER_CALL:
        raise _invalid("point_invalid", f"Send 1 to {MAX_POINTS_PER_CALL} points per call.")
    for p in points:
        if not (-90 <= p.latitude <= 90 and -180 <= p.longitude <= 180) or (
                p.accuracy_m is not None and p.accuracy_m < 0) or _aware(p.recorded_at) > _aware(now) + FUTURE_TOLERANCE:
            raise _invalid("point_invalid", "A location point is not valid.")
        if _aware(p.recorded_at) < _aware(now) - timedelta(seconds=max_age_seconds):
            raise _invalid("point_too_old", "A location point is too old.", max_age_seconds=max_age_seconds)
    last_received = db.scalar(select(JobLocationPoint.received_at).where(JobLocationPoint.job_id == job.id)
                              .order_by(JobLocationPoint.received_at.desc()).limit(1))
    if last_received is not None and _aware(now) - _aware(last_received) < timedelta(seconds=min_interval_seconds):
        retry = max(1, math.ceil(min_interval_seconds - (_aware(now) - _aware(last_received)).total_seconds()))
        raise ApiError(ErrorCode.RATE_LIMITED, "Send location points less often.",
                       details={"reason": "rate_limited"}, headers={"Retry-After": str(retry)})
    have = {_aware(t) for t in db.scalars(select(JobLocationPoint.recorded_at).where(JobLocationPoint.job_id == job.id))}
    stored = 0
    for p in sorted(points, key=lambda x: x.recorded_at):
        recorded = _aware(p.recorded_at)
        if recorded in have:
            continue
        have.add(recorded)
        db.add(JobLocationPoint(job_id=job.id, worker_id=worker_id, latitude=p.latitude, longitude=p.longitude,
                                accuracy_m=p.accuracy_m, recorded_at=recorded, received_at=now))
        stored += 1
    db.flush()
    return stored


def latest_point(db: Session, job_id: str) -> JobLocationPoint | None:
    return db.scalar(select(JobLocationPoint).where(JobLocationPoint.job_id == job_id)
                     .order_by(JobLocationPoint.recorded_at.desc()).limit(1))


def distance_to_job_m(point: JobLocationPoint | None, job: Job) -> float | None:
    if point is None:
        return None
    return meters_between(point.latitude, point.longitude, job.latitude, job.longitude)


def eta_minutes(point: JobLocationPoint | None, job: Job, speed_kmh: int) -> int | None:
    """The mock ETA, in whole minutes (rounded up); None without a position."""
    distance = distance_to_job_m(point, job)
    if distance is None:
        return None
    return max(0, math.ceil(distance / 1000 / speed_kmh * 60))


def _position(point: JobLocationPoint | None) -> dict[str, object] | None:
    if point is None:
        return None
    return {"lat": point.latitude, "lng": point.longitude, "recorded_at": _iso(point.recorded_at)}


def tracking_state(db: Session, job: Job, speed_kmh: int) -> dict[str, object]:
    """E-62 / E-64 payload. 409 `tracking_not_active` before the journey starts and after a cancellation; after arrival
    only `{status: "arrived"}` (no position)."""
    status = JobStatus(job.status)
    if status is JobStatus.EN_ROUTE:
        point = latest_point(db, job.id)
        return {"status": "en_route", "position": _position(point), "eta_minutes": eta_minutes(point, job, speed_kmh),
                "eta_source": "server"}
    if status in ARRIVED_OR_LATER:
        return {"status": "arrived"}
    raise ApiError(ErrorCode.CONFLICT, "Tracking has not started or has ended.",
                   details={"reason": "tracking_not_active"})


# --- share links ----------------------------------------------------------------------------------------------


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_link(db: Session, job: Job, customer_id: str, now: datetime) -> tuple[JobShareLink, str]:
    """E-63: only while the job is `accepted` or `en_route` (409 `tracking_not_active`). The token is returned ONCE."""
    if job.status not in (JobStatus.ACCEPTED.value, JobStatus.EN_ROUTE.value):
        raise ApiError(ErrorCode.CONFLICT, "A trip can be shared only between acceptance and arrival.",
                       details={"reason": "tracking_not_active"})
    active = db.scalars(select(JobShareLink).where(JobShareLink.job_id == job.id, JobShareLink.revoked_at.is_(None))).all()
    if len(active) >= MAX_ACTIVE_LINKS_PER_JOB:
        raise ApiError(ErrorCode.CONFLICT, "Too many active share links for this booking.",
                       details={"reason": "share_link_limit"})
    token = secrets.token_urlsafe(16)  # 128 bits
    link = JobShareLink(id=f"shl-{uuid4().hex}", job_id=job.id, customer_id=customer_id, token_hash=_hash(token),
                        created_at=now)
    db.add(link)
    db.flush()
    return link, token


def revoke_link(db: Session, job: Job, customer_id: str, link_id: str, now: datetime) -> None:
    link = db.get(JobShareLink, link_id)
    if link is None or link.job_id != job.id or link.customer_id != customer_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Share link not found.")
    if link.revoked_at is None:
        link.revoked_at = now
        db.flush()


def view_by_token(db: Session, token: str, now: datetime, speed_kmh: int) -> dict[str, object]:
    """E-64 (public). 404 unknown token; 410 `link_expired` after arrival, cancellation or revocation. EVERY view is logged.
    Only the partner's first name is shown: no phone, no address, no booking details."""
    link = db.scalar(select(JobShareLink).where(JobShareLink.token_hash == _hash(token)))
    if link is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    job = db.get(Job, link.job_id)
    assert job is not None
    if link.revoked_at is not None:
        db.add(JobShareView(link_id=link.id, viewed_at=now, outcome="revoked"))
        db.commit()  # the view is logged although the request answers an error
        raise _expired()
    if job.status not in (JobStatus.ACCEPTED.value, JobStatus.EN_ROUTE.value):
        db.add(JobShareView(link_id=link.id, viewed_at=now, outcome="ended"))
        db.commit()
        raise _expired()
    db.add(JobShareView(link_id=link.id, viewed_at=now, outcome="shown"))
    db.flush()
    point = latest_point(db, job.id) if job.status == JobStatus.EN_ROUTE.value else None
    first = (job.assigned_worker.name.strip().split()[0] if job.assigned_worker and job.assigned_worker.name.strip()
             else None)
    return {"trip_status": job.status, "position": _position(point),
            "eta_minutes": eta_minutes(point, job, speed_kmh), "partner_first_name": first}


def _expired() -> ApiError:
    """An ended or revoked link: 404 `link_expired` (contract E-64: 404/410), the same answer for both."""
    return ApiError(ErrorCode.NOT_FOUND, "This link has expired.", details={"reason": "link_expired"})
