"""F3 (handover 10F/10G): the idempotency service reserves the key before it does the work, so two concurrent requests
with one key run the work (which may call a payment provider) ONCE. Real parallel transactions on PostgreSQL only."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

import app.db.models  # noqa: F401
from app.db.session import Database
from app.idempotency import service as idem
from app.idempotency.models import IdempotencyRecord
from tests.disposable_db import disposable_postgres_url

PG_URL = disposable_postgres_url()
pytestmark = pytest.mark.skipif(not PG_URL, reason="set ECOHOMELY_TEST_POSTGRES_URL to a disposable PostgreSQL")
NOW = datetime(2030, 1, 1, 6, 0, tzinfo=UTC)


@pytest.fixture
def pg() -> Any:
    assert PG_URL
    db = Database(PG_URL)
    IdempotencyRecord.__table__.drop(db.engine, checkfirst=True)
    IdempotencyRecord.__table__.create(db.engine)
    yield db
    IdempotencyRecord.__table__.drop(db.engine, checkfirst=True)
    db.dispose()


def _run_two(db: Database, body: Any = None, bodies: tuple[Any, Any] | None = None) -> tuple[list[Any], int]:
    calls = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def one(index: int) -> Any:
        def produce() -> tuple[int, Any]:
            with lock:
                calls.append(index)
            time.sleep(0.6)  # the provider call: a second request must not get in here
            return 201, {"worked": True}

        barrier.wait()
        with db.session_factory() as session, session.begin():
            payload = bodies[index] if bodies else body
            return idem.run_once(session, scope="s", actor="a", key="k-same", body=payload, now=NOW, produce=produce)

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(one, i) for i in (0, 1)]
        results = []
        for future in futures:
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001 - a refusal is a result here
                results.append(exc)
    return results, len(calls)


def test_two_concurrent_requests_with_one_key_run_the_work_once(pg: Database) -> None:
    results, work_runs = _run_two(pg, body={"x": 1})
    assert work_runs == 1  # the provider call happened once
    assert sorted(r[2] for r in results) == [False, True], results  # one worked, one replayed the result
    assert results[0][:2] == results[1][:2] == (201, {"worked": True})
    with pg.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 1


def test_concurrent_requests_with_one_key_and_different_bodies_run_the_work_once(pg: Database) -> None:
    results, work_runs = _run_two(pg, bodies=({"x": 1}, {"x": 2}))
    assert work_runs == 1
    kinds = sorted(type(r).__name__ for r in results)
    assert kinds == ["ApiError", "tuple"], results  # the loser is refused: 409 idempotency_key_reused