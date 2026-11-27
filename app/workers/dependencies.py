from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.auth.dependencies import CurrentWorker
from app.core.errors import ApiError, ErrorCode
from app.db.session import get_db
from app.workers.models import Worker

# Phase 2.9C: committed before the response is sent (see `get_db`).
DbSession = Annotated[Session, Depends(get_db, scope="function")]


def get_current_worker_record(identity: CurrentWorker, db: DbSession) -> Worker:
    """The authenticated worker's DB row. The DB, not the token, is the
    source of truth for the profile; a token whose identity has no matching
    worker (or claims the wrong workforce type) is rejected."""
    worker = db.get(Worker, identity.worker_id)
    if worker is None or worker.workforce_type != identity.workforce_type.value:
        raise ApiError(ErrorCode.UNAUTHORIZED, "No worker account matches this identity.")
    if not worker.active:
        # Cycle 4: machine-readable reason (the app shows "awaiting activation").
        raise ApiError(ErrorCode.FORBIDDEN, "This worker account is inactive.", details={"reason": "worker_inactive"})
    return worker


CurrentWorkerRecord = Annotated[Worker, Depends(get_current_worker_record)]


def get_worker_record_any_state(identity: CurrentWorker, db: DbSession) -> Worker:
    """T-M2b (contract S1, E-13): the worker row of a partner who may not be activated yet. Training (gate 5) happens
    BEFORE activation (gate 6), so the training routes cannot require an active worker. Same identity checks otherwise."""
    worker = db.get(Worker, identity.worker_id)
    if worker is None or worker.workforce_type != identity.workforce_type.value:
        raise ApiError(ErrorCode.UNAUTHORIZED, "No worker account matches this identity.")
    return worker


AnyStateWorkerRecord = Annotated[Worker, Depends(get_worker_record_any_state)]
