"""T-M1a: `Idempotency-Key` for create and money calls (contract section 1).

Same key + same body -> the original status and response, nothing written again. Same key + a different
body -> 409 `idempotency_key_reused`. The key is scoped to (route scope, actor), so two people cannot collide.
Only successful results are stored: a refused request is rolled back with everything it wrote, so a retry
with the same key runs again."""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.idempotency.models import IdempotencyRecord


PENDING = 0  # status_code of a reserved key whose result is not written yet (never visible after commit)


def fingerprint_of(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def run_once(db: Session, *, scope: str, actor: str, key: str, body: Any, now: datetime,
             produce: Callable[[], tuple[int, Any]]) -> tuple[int, Any, bool]:
    """Returns (status_code, response, replayed). `produce` returns (status, JSON-serialisable response).

    F3 (handover 10F): the key is RESERVED FIRST, then `produce` runs (it may call a payment provider). The
    reservation is a row inserted and flushed before `produce`; the unique (scope, actor, key) index makes a
    concurrent request with the same key WAIT (PostgreSQL) until this transaction ends and then fail on the index,
    so `produce` runs once per key. The row holds `status_code = 0` until the result is written; if `produce`
    refuses or fails, the caller rolls the transaction back and the reservation disappears with everything else."""
    fingerprint = fingerprint_of(body)
    record = _find(db, scope, actor, key)
    if record is None:
        record = IdempotencyRecord(scope=scope, actor=actor, key=key, fingerprint=fingerprint, status_code=PENDING,
                                   response={}, created_at=now)
        try:
            with db.begin_nested():  # the reservation
                db.add(record)
                db.flush()
        except IntegrityError:
            record = _find(db, scope, actor, key)  # the winner, now committed
            if record is None:
                raise
        else:
            status, response = produce()
            record.status_code, record.response = status, response
            db.flush()
            return status, response, False
    if record.fingerprint != fingerprint:
        raise ApiError(ErrorCode.CONFLICT, "This idempotency key was used for a different request.",
                       details={"reason": "idempotency_key_reused"})
    if record.status_code == PENDING:  # only reachable when another request's reservation is still open
        raise ApiError(ErrorCode.CONFLICT, "A request with this idempotency key is already being processed.",
                       details={"reason": "idempotency_in_progress"})
    return record.status_code, record.response, True


def _find(db: Session, scope: str, actor: str, key: str) -> IdempotencyRecord | None:
    return db.scalar(select(IdempotencyRecord).where(
        IdempotencyRecord.scope == scope, IdempotencyRecord.actor == actor, IdempotencyRecord.key == key))