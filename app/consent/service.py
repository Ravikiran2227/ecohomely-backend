"""T2-M1: record and read consent; the fail-closed check used before any non-transactional send.

- `record` appends a decision. Re-sending the current decision (same opt-in and text version) appends nothing
  and returns the current row, so a repeated PUT is harmless.
- `current` is the newest row per (channel, purpose) for one subject.
- `is_allowed` is True only when the newest row for exactly this subject, channel and purpose is an opt-in. Any
  other case (no row, opt-out, unknown value, any error while reading) is False: fail closed."""

import logging
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.consent.models import ConsentRecord, ConsentSource, SubjectType

logger = logging.getLogger(__name__)


def _norm(value: str) -> str:
    return value.strip().lower()


def latest(db: Session, subject_type: SubjectType, subject_id: str, channel: str, purpose: str) -> ConsentRecord | None:
    return db.scalar(select(ConsentRecord).where(
        ConsentRecord.subject_type == subject_type.value, ConsentRecord.subject_id == subject_id,
        ConsentRecord.channel == _norm(channel), ConsentRecord.purpose == _norm(purpose))
        .order_by(ConsentRecord.id.desc()).limit(1))


def record(db: Session, *, subject_type: SubjectType, subject_id: str, channel: str, purpose: str, opt_in: bool,
           text_version: str, source: ConsentSource, recorded_by: str, now: datetime,
           source_ref: str | None = None) -> tuple[ConsentRecord, bool]:
    """(the current row, True if a new row was appended)."""
    current_row = latest(db, subject_type, subject_id, channel, purpose)
    text_version = text_version.strip()
    if current_row is not None and current_row.opt_in == opt_in and current_row.text_version == text_version:
        return current_row, False
    row = ConsentRecord(subject_type=subject_type.value, subject_id=subject_id, channel=_norm(channel),
                        purpose=_norm(purpose), opt_in=opt_in, text_version=text_version, source=source.value,
                        source_ref=source_ref, recorded_by=recorded_by, recorded_at=now)
    db.add(row)
    db.flush()
    logger.info("consent recorded: subject=%s:%s channel=%s purpose=%s opt_in=%s source=%s", subject_type.value,
                subject_id, row.channel, row.purpose, opt_in, source.value)
    return row, True


def current(db: Session, subject_type: SubjectType, subject_id: str) -> list[ConsentRecord]:
    """The newest row per (channel, purpose) for the subject, ordered by channel then purpose."""
    newest = (select(func.max(ConsentRecord.id))
              .where(ConsentRecord.subject_type == subject_type.value, ConsentRecord.subject_id == subject_id)
              .group_by(ConsentRecord.channel, ConsentRecord.purpose))
    return list(db.scalars(select(ConsentRecord).where(ConsentRecord.id.in_(newest))
                           .order_by(ConsentRecord.channel, ConsentRecord.purpose)))


def is_allowed(db: Session, subject_type: SubjectType, subject_id: str, channel: str, purpose: str) -> bool:
    """Fail closed: True only for a current opt-in; False for anything else, including any error."""
    try:
        row = latest(db, subject_type, subject_id, channel, purpose)
    except Exception:  # noqa: BLE001 - fail closed; the type only (no personal data) is logged
        logger.exception("consent check failed; treated as not allowed")
        return False
    return bool(row is not None and row.opt_in)
