"""Instant Cycle 3: start / completion OTP rules (`app/otp/models.py`).

- A 6-digit code from `secrets`, returned ONCE to the booking's customer;
  only HMAC-SHA256(pepper, "job_id|purpose|code") is stored and compared in
  constant time. Codes are never logged.
- Issue: while the job is in `ISSUABLE[purpose]`; not once verified; a
  cooldown between issues and a cap on issues per purpose; issuing
  supersedes the active code.
- Verify (the job's assigned worker): while the job is in
  `VERIFIABLE[purpose]`; the active code must be unexpired; each wrong
  entry counts, and the code locks at the attempt limit.
- `require_verified` is the gate used by confirm-scope (start) and evidence
  submission (completion) while INSTANT_OTP_ENABLED."""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.otp.models import ISSUABLE, VERIFIABLE, JobOtp, OtpPurpose, OtpStatus

# PUBLIC development pepper (refused in production by `Settings`).
DEV_PEPPER = "ecohomely-dev-otp-pepper-not-secret-000000"
CODE_DIGITS = 6


@dataclass(frozen=True)
class OtpLimits:
    pepper: str
    ttl: timedelta
    max_attempts: int
    max_issues: int
    cooldown: timedelta

    @classmethod
    def from_settings(cls, settings: object) -> "OtpLimits":
        pepper = getattr(settings, "instant_otp_pepper", None)
        return cls(pepper=pepper.get_secret_value() if pepper is not None else DEV_PEPPER,
                   ttl=timedelta(minutes=getattr(settings, "instant_otp_ttl_minutes", 10)),
                   max_attempts=getattr(settings, "instant_otp_max_attempts", 5),
                   max_issues=getattr(settings, "instant_otp_max_issues", 5),
                   cooldown=timedelta(seconds=getattr(settings, "instant_otp_issue_cooldown_seconds", 30)))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite returns naive UTC


def code_hash(pepper: str, job_id: str, purpose: OtpPurpose, code: str) -> str:
    return hmac.new(pepper.encode(), f"{job_id}|{purpose.value}|{code}".encode(), hashlib.sha256).hexdigest()


def _conflict(message: str, reason: str, **details: object) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason, **details})


def _rows(db: Session, job_id: str, purpose: OtpPurpose) -> list[JobOtp]:
    return list(db.scalars(select(JobOtp).where(JobOtp.job_id == job_id, JobOtp.purpose == purpose.value)
                           .order_by(JobOtp.created_at, JobOtp.id)))


def _active(db: Session, job_id: str, purpose: OtpPurpose, *, lock: bool = False) -> JobOtp | None:
    query = select(JobOtp).where(JobOtp.job_id == job_id, JobOtp.purpose == purpose.value,
                                 JobOtp.status == OtpStatus.ACTIVE.value)
    return db.scalar(query.with_for_update() if lock else query)


def verified(db: Session, job_id: str, purpose: OtpPurpose) -> JobOtp | None:
    return db.scalar(select(JobOtp).where(JobOtp.job_id == job_id, JobOtp.purpose == purpose.value,
                                          JobOtp.status == OtpStatus.VERIFIED.value))


@dataclass(frozen=True)
class OtpState:
    purpose: OtpPurpose
    issuable: bool
    verified_at: datetime | None
    active_expires_at: datetime | None
    attempts_remaining: int | None
    issues_remaining: int


def state(db: Session, job: Job, purpose: OtpPurpose, limits: OtpLimits, now: datetime) -> OtpState:
    rows = _rows(db, job.id, purpose)
    done = next((r for r in rows if r.status == OtpStatus.VERIFIED.value), None)
    active = next((r for r in rows if r.status == OtpStatus.ACTIVE.value and _aware(r.expires_at) > now), None)
    issues_remaining = max(0, limits.max_issues - len(rows))
    return OtpState(
        purpose=purpose,
        issuable=done is None and JobStatus(job.status) in ISSUABLE[purpose] and issues_remaining > 0,
        verified_at=_aware(done.verified_at) if done and done.verified_at else None,
        active_expires_at=_aware(active.expires_at) if active else None,
        attempts_remaining=limits.max_attempts - active.attempts if active else None,
        issues_remaining=issues_remaining)


def issue(db: Session, job: Job, customer_id: str, purpose: OtpPurpose, limits: OtpLimits,
          now: datetime) -> tuple[str, JobOtp, int]:
    """(code, row, issues remaining). The code exists only in this return value."""
    db.execute(select(Job.id).where(Job.id == job.id).with_for_update())  # serialise issues per job
    if verified(db, job.id, purpose) is not None:
        raise _conflict("This code has already been used.", "otp_already_verified", purpose=purpose.value)
    if JobStatus(job.status) not in ISSUABLE[purpose]:
        raise _conflict("A code can't be issued for this booking right now.", "otp_not_issuable",
                        purpose=purpose.value, job_status=job.status)
    rows = _rows(db, job.id, purpose)
    if len(rows) >= limits.max_issues:
        raise _conflict("No more codes can be issued for this booking. Contact support.", "otp_issue_limit",
                        purpose=purpose.value)
    if rows and (wait := (_aware(rows[-1].created_at) + limits.cooldown - now).total_seconds()) > 0:
        raise _conflict("Please wait before requesting a new code.", "otp_issue_cooldown", purpose=purpose.value,
                        retry_after_seconds=int(wait) + 1)
    db.execute(update(JobOtp).where(JobOtp.job_id == job.id, JobOtp.purpose == purpose.value,
                                    JobOtp.status == OtpStatus.ACTIVE.value)
               .values(status=OtpStatus.SUPERSEDED.value, updated_at=now).execution_options(synchronize_session=False))
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    row = JobOtp(id=f"otp-{uuid4().hex}", job_id=job.id, purpose=purpose.value, status=OtpStatus.ACTIVE.value,
                 code_hash=code_hash(limits.pepper, job.id, purpose, code), attempts=0,
                 issued_by_customer_id=customer_id, expires_at=now + limits.ttl, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    return code, row, limits.max_issues - len(rows) - 1


def verify(db: Session, job: Job, worker_id: str, purpose: OtpPurpose, code: str, limits: OtpLimits,
           now: datetime) -> JobOtp:
    """The verified row. A replay of a verified purpose returns it again."""
    done = verified(db, job.id, purpose)
    if done is not None:
        return done
    if JobStatus(job.status) not in VERIFIABLE[purpose]:
        raise _conflict("This code can't be checked at this stage of the job.", "otp_not_verifiable",
                        purpose=purpose.value, job_status=job.status)
    active = _active(db, job.id, purpose, lock=True)
    if active is None:
        rows = _rows(db, job.id, purpose)
        if rows and rows[-1].status == OtpStatus.LOCKED.value:  # the latest code was locked
            raise _conflict("Too many wrong codes. Ask the customer for a new code.", "otp_locked",
                            purpose=purpose.value)
        raise _conflict("Ask the customer to share their code from the app.", "otp_not_issued", purpose=purpose.value)
    if _aware(active.expires_at) <= now:
        raise _conflict("This code has expired. Ask the customer for a new code.", "otp_expired",
                        purpose=purpose.value)
    if not hmac.compare_digest(active.code_hash, code_hash(limits.pepper, job.id, purpose, code)):
        active.attempts += 1
        active.updated_at = now
        remaining = limits.max_attempts - active.attempts
        if remaining <= 0:
            active.status = OtpStatus.LOCKED.value
        db.flush()
        # Committed by the request even though the response is an error: the
        # route converts this into a 422 AFTER the session commits.
        raise OtpInvalid(remaining)
    active.status, active.verified_at, active.verified_by_worker_id = OtpStatus.VERIFIED.value, now, worker_id
    active.updated_at = now
    db.flush()
    return active


class OtpInvalid(Exception):
    """A wrong code. Not an ApiError: the attempt must be committed first."""

    def __init__(self, attempts_remaining: int) -> None:
        super().__init__("otp_invalid")
        self.attempts_remaining = max(0, attempts_remaining)


def require_verified(db: Session, job_id: str, purpose: OtpPurpose) -> None:
    if verified(db, job_id, purpose) is None:
        message = ("Enter the customer's start code first." if purpose is OtpPurpose.START
                   else "Enter the customer's completion code first.")
        raise _conflict(message, "otp_required", purpose=purpose.value)
