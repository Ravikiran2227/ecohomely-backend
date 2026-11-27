"""SQLAlchemy engine/session setup.

Creating the engine does not open a connection, so the API starts even
when PostgreSQL is down; `/health` then reports the database as
unavailable, and any request that needs a session gets a 503 `unavailable`
error instead of a crash.
"""

import logging
from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.errors import ApiError, ErrorCode

logger = logging.getLogger(__name__)

# Phase 2.9F (R10): TCP keepalives and a cap on unacknowledged sends, so a
# pooled PostgreSQL connection to a server the network has lost fails after
# about 15 s instead of when the operating system gives up (up to ~15 min on
# Linux). `tcp_user_timeout` is Linux-only; libpq ignores it elsewhere. It
# does not bound a server that still acknowledges TCP but never answers.
POSTGRES_TCP_ARGS = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10,
                     "keepalives_count": 3, "tcp_user_timeout": 15000}

# Errors that mean "the database cannot serve this request now" -> 503. A pool
# with no free connection within its timeout is one (Phase 2.9F; was a 500).
DATABASE_UNAVAILABLE_ERRORS = (OperationalError, PoolTimeoutError)


def real_sqlite_transactions(engine: Engine) -> None:
    """OPT-IN for SQLite engines (tests and local tools only; production is PostgreSQL); not applied by default,
    because some concurrency tests rely on the driver's lenient locking. The legacy `sqlite3` driver does not start a
    transaction before a SAVEPOINT, so RELEASE of the outermost savepoint COMMITS: work that a request later rolls
    back (a refused request) would survive. The documented SQLAlchemy recipe makes the driver leave transaction
    control to SQLAlchemy and emits BEGIN itself, so savepoints, rollbacks and reservations (F3: the idempotency
    key and the payment row are reserved first) behave as they do on PostgreSQL. Call it right after creating the
    `Database` (it disposes the pool so every connection is opened with the hooks)."""

    @event.listens_for(engine, "connect")
    def _connect(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        dbapi_connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(connection):  # type: ignore[no-untyped-def]
        connection.exec_driver_sql("BEGIN")

    engine.dispose()


class Database:
    def __init__(self, url: str, *, connect_timeout_seconds: int = 3) -> None:
        connect_args = (
            {"connect_timeout": connect_timeout_seconds, **POSTGRES_TCP_ARGS} if url.startswith("postgresql") else {}
        )
        self.engine: Engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
        # Phase 2.9F (R10): the reachability check (/health, /ready, startup)
        # opens a fresh connection every time, so `connect_timeout` bounds it
        # even when the server hangs. A pooled connection's pre-ping has no
        # read timeout and would wait for minutes.
        self.probe_engine: Engine = create_engine(url, poolclass=NullPool, connect_args=connect_args)
        self.session_factory = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

    def is_reachable(self) -> bool:
        try:
            with self.probe_engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return True
        except Exception as exc:  # noqa: BLE001 - any failure means "not reachable"
            logger.warning("Database connectivity check failed: %s", exc.__class__.__name__)
            return False

    def dispose(self) -> None:
        self.engine.dispose()
        self.probe_engine.dispose()


def get_database(request: Request) -> Database:
    return request.app.state.database


def get_db(request: Request) -> Iterator[Session]:
    """Request-scoped session: commits on success, rolls back on error.

    Phase 2.9C: always depend on it as `Depends(get_db, scope="function")`
    (`DbSession`, `get_current_worker`). With FastAPI's default scope the
    code after `yield` runs AFTER the response has been sent, so a client
    could receive 200 before the commit — or although the commit then
    failed. With `scope="function"` it runs when the endpoint returns,
    before the response: a failed commit becomes the 503 below."""
    session = get_database(request).session_factory()
    # Instant Cycle 3: job events write notification outbox rows only while
    # INSTANT_NOTIFICATIONS_ENABLED (`app/jobs/events.record_job_event`).
    settings = getattr(request.app.state, "settings", None)
    session.info["instant_notifications_enabled"] = bool(getattr(settings, "instant_notifications_enabled", False))
    try:
        yield session
        session.commit()
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        session.rollback()
        raise ApiError(ErrorCode.UNAVAILABLE, "Database is unavailable.") from exc
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
