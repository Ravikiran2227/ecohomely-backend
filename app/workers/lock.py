"""The worker-row lock (Module 45).

For a given worker, the final dispatch readiness check
(`app/dispatch/service.require_capacity`) and the authoritative
availability / max-capacity writes (`app/availability/service`) serialise
on the worker's EXISTING `workers` row: `SELECT … FOR UPDATE` by primary
key, held until the request transaction ends. One row; never a table,
global or advisory lock. Every holder locks exactly one worker row and
takes it before any other write of its transaction, so there is no lock
cycle. SQLite has no row locks and omits the clause."""

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.workers.models import Worker


def worker_lock(worker_id: str) -> Select[tuple[str]]:
    return select(Worker.id).where(Worker.id == worker_id).with_for_update()


def lock_worker(db: Session, worker_id: str) -> None:
    db.execute(worker_lock(worker_id))
