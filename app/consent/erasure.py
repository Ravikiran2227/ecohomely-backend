"""G4 (handover v1.25 10I): the audited two-person erasure of one subject's consent records. NEW / RECONSTRUCTED.

    request  a Compliance officer (CM) asks to erase the consent rows of one customer or partner (reason required)
    decide   a DIFFERENT CM or a Super admin approves (the rows are deleted in the same transaction) or rejects

This is the only code that deletes `consent_records`. On PostgreSQL the 0041 trigger admits a DELETE only for the
subject of the approved request this transaction names (`set_config('ecohomely.consent_erasure', id, true)`, reset
right after) and refuses TRUNCATE. The audit never holds a consent row, only the request id, the subject and counts.
The future two-person customer deletion (F7, retention policy pending) erases consent through this path."""

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.audit.service import record
from app.consent.models import ConsentErasureRequest, ConsentRecord, ErasureState, SubjectType
from app.core.errors import ApiError, ErrorCode

ITEM_PREFIX = "ce-"
SETTING = "ecohomely.consent_erasure"


def item_id(row: ConsentErasureRequest) -> str:
    return f"{ITEM_PREFIX}{row.id}"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def item(db: Session, row: ConsentErasureRequest) -> dict[str, Any]:
    pending = db.scalar(select(func.count()).select_from(ConsentRecord).where(
        ConsentRecord.subject_type == row.subject_type, ConsentRecord.subject_id == row.subject_id)) or 0
    return {"id": item_id(row), "kind": "consent_erasure", "subject_type": row.subject_type,
            "subject_id": row.subject_id, "reason_code": row.reason_code, "note": row.note, "status": row.state,
            "proposed_by": row.requested_by, "proposed_at": _iso(row.requested_at), "decided_by": row.decided_by,
            "decided_at": _iso(row.decided_at), "decision_reason": row.decision_reason,
            "erased_count": row.erased_count, "consent_rows_now": int(pending)}


def _conflict(reason: str, message: str) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason})


def get(db: Session, ref: str, *, lock: bool = False) -> ConsentErasureRequest:
    number = ref[len(ITEM_PREFIX):] if ref.startswith(ITEM_PREFIX) else ""
    row = None
    if number.isdigit():
        query = select(ConsentErasureRequest).where(ConsentErasureRequest.id == int(number))
        row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No such erasure request.", details={"reason": "erasure_unknown"})
    return row


def request(db: Session, *, subject_type: SubjectType, subject_id: str, reason_code: str, note: str | None,
            actor: str, roles: frozenset[str], now: datetime) -> ConsentErasureRequest:
    if db.scalar(select(ConsentErasureRequest.id).where(
            ConsentErasureRequest.subject_type == subject_type.value, ConsentErasureRequest.subject_id == subject_id,
            ConsentErasureRequest.state == ErasureState.PENDING.value)) is not None:
        raise _conflict("erasure_pending", "An erasure request for this subject is already pending.")
    row = ConsentErasureRequest(subject_type=subject_type.value, subject_id=subject_id, reason_code=reason_code,
                                note=note, requested_by=actor, requested_at=now, state=ErasureState.PENDING.value)
    db.add(row)
    db.flush()
    record(db, kind="consent.erasure_requested", actor=actor, roles=roles, subject=f"{subject_type.value}:{subject_id}",
           now=now, reason_code=reason_code, after={"request": item_id(row)})
    return row


def _erase(db: Session, row: ConsentErasureRequest) -> int:
    postgres = db.get_bind().dialect.name == "postgresql"
    if postgres:
        db.execute(text("SELECT set_config(:name, :value, true)"), {"name": SETTING, "value": str(row.id)})
    try:
        result = db.execute(delete(ConsentRecord).where(ConsentRecord.subject_type == row.subject_type,
                                                        ConsentRecord.subject_id == row.subject_id))
    finally:
        if postgres:
            db.execute(text("SELECT set_config(:name, '', true)"), {"name": SETTING})
    return int(result.rowcount or 0)


def decide(db: Session, *, ref: str, approve: bool, reason_code: str | None, actor: str, roles: frozenset[str],
           now: datetime) -> ConsentErasureRequest:
    row = get(db, ref, lock=True)
    if row.state != ErasureState.PENDING.value:
        raise _conflict("already_decided", "This erasure request is already decided.")
    if row.requested_by == actor:
        raise _conflict("separation_of_duties", "A different person must decide an erasure request.")
    if not approve and not reason_code:
        raise ApiError(ErrorCode.VALIDATION, "A reason is required to reject.",
                       details={"reason": "reason_required"})
    subject_rows = (ConsentRecord.subject_type == row.subject_type, ConsentRecord.subject_id == row.subject_id)
    # One UPDATE only (the 0041 trigger admits no change after the decision): the count is read BEFORE the row is
    # touched (a query autoflushes), then everything is written in one flush, then the rows are deleted.
    count = (db.scalar(select(func.count()).select_from(ConsentRecord).where(*subject_rows)) or 0) if approve else None
    row.state = (ErasureState.APPROVED if approve else ErasureState.REJECTED).value
    row.decided_by, row.decided_at, row.decision_reason, row.erased_count = actor, now, reason_code, count
    db.flush()
    subject = f"{row.subject_type}:{row.subject_id}"
    record(db, kind="consent.erasure_decided", actor=actor, roles=roles, subject=subject, now=now,
           reason_code=reason_code, after={"request": item_id(row), "decision": row.state})
    if approve:
        erased = _erase(db, row)
        record(db, kind="consent.erased", actor=actor, roles=roles, subject=subject, now=now,
               after={"request": item_id(row), "erased_count": erased})
    return row


def listing(db: Session, *, state: ErasureState | None, limit: int, offset: int) -> dict[str, Any]:
    query = select(ConsentErasureRequest)
    if state is not None:
        query = query.where(ConsentErasureRequest.state == state.value)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(ConsentErasureRequest.id.desc()).limit(limit).offset(offset)).all()
    return {"items": [item(db, r) for r in rows], "limit": limit, "offset": offset, "total": total,
            "has_more": offset + limit < total}
