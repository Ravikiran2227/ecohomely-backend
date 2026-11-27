"""Phase 2.6: a database lease for maintenance runs (PostgreSQL and SQLite).

`acquire` either inserts the lease row or takes over an EXPIRED one with a
single conditional UPDATE, so of two concurrent starters exactly one wins;
`release` removes only its own lease. Each call is its own short
transaction, independent of the work the run does."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.maintenance.models import MaintenanceLock


def new_holder() -> str:
    return f"run-{uuid4().hex}"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def acquire(engine: Engine, name: str, holder: str, *, now: datetime, ttl: timedelta) -> bool:
    """True when `holder` now holds the lease on `name` until `now + ttl`."""
    expires_at = now + ttl
    try:
        with Session(engine) as session, session.begin():
            session.add(MaintenanceLock(name=name, holder=holder, acquired_at=now, expires_at=expires_at))
        return True
    except IntegrityError:
        pass  # held, or a crashed run's lease is still there
    with Session(engine) as session, session.begin():
        taken = session.execute(
            update(MaintenanceLock)
            .where(MaintenanceLock.name == name, MaintenanceLock.expires_at <= now)
            .values(holder=holder, acquired_at=now, expires_at=expires_at)
            .execution_options(synchronize_session=False))
        return taken.rowcount == 1


def holder_of(engine: Engine, name: str) -> tuple[str, datetime] | None:
    with Session(engine) as session:
        lock = session.get(MaintenanceLock, name)
        return (lock.holder, _aware(lock.expires_at)) if lock else None


def lease_of(engine: Engine, name: str) -> tuple[str, datetime, datetime] | None:
    """Instant Cycle 5 / D7: (holder, acquired_at, expires_at) of the lease on `name`, or None.
    Read-only; it never takes or changes a lease."""
    with Session(engine) as session:
        lock = session.get(MaintenanceLock, name)
        return (lock.holder, _aware(lock.acquired_at), _aware(lock.expires_at)) if lock else None


def release(engine: Engine, name: str, holder: str) -> None:
    with Session(engine) as session, session.begin():
        session.execute(delete(MaintenanceLock).where(MaintenanceLock.name == name,
                                                      MaintenanceLock.holder == holder))
