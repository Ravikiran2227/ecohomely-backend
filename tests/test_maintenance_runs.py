"""Phase 2.6: maintenance runs that may be scheduled — the `maintenance_locks`
lease and the bounded, non-overlapping `ops cleanup-raw` run.

SQLite and the disposable PostgreSQL only; storage is the in-memory test
double (no Azure). Nothing here schedules anything."""

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.db.session import Database
from app.evidence import ops
from app.evidence.service import EvidenceLimits
from app.maintenance.lock import acquire, holder_of, release
from tests.test_evidence_lifecycle import Env, add_job, database, env  # noqa: F401 - fixtures
from tests.test_evidence_raw_lifecycle import _processed, _raw, _start
from tests.evidence_fakes import jpeg_bytes

T0 = datetime(2030, 1, 3, 4, 30, tzinfo=UTC)
TTL = timedelta(minutes=20)


# --- The lease -------------------------------------------------------------------------------------------------

def test_one_holder_at_a_time_and_only_the_holder_releases(database: Database) -> None:
    engine = database.engine
    assert acquire(engine, "job-x", "run-1", now=T0, ttl=TTL)
    assert not acquire(engine, "job-x", "run-2", now=T0 + timedelta(minutes=1), ttl=TTL)
    assert holder_of(engine, "job-x") == ("run-1", T0 + TTL)
    release(engine, "job-x", "run-2")  # not the holder: no effect
    assert holder_of(engine, "job-x") == ("run-1", T0 + TTL)
    assert acquire(engine, "other-job", "run-2", now=T0, ttl=TTL)  # leases are per command
    release(engine, "job-x", "run-1")
    assert holder_of(engine, "job-x") is None
    assert acquire(engine, "job-x", "run-3", now=T0 + timedelta(minutes=2), ttl=TTL)


def test_a_crashed_runs_lease_expires_and_is_taken_over_once(database: Database) -> None:
    engine = database.engine
    assert acquire(engine, "job-x", "crashed", now=T0, ttl=TTL)
    later = T0 + TTL + timedelta(seconds=1)
    assert acquire(engine, "job-x", "run-2", now=later, ttl=TTL)
    assert not acquire(engine, "job-x", "run-3", now=later, ttl=TTL)
    release(engine, "job-x", "crashed")  # the crashed run's late release cannot free run-2's lease
    assert holder_of(engine, "job-x") == ("run-2", later + TTL)


def test_concurrent_starters_get_exactly_one_lease(database: Database) -> None:
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def start(n: int) -> None:
        barrier.wait()
        results.append(acquire(database.engine, "job-x", f"run-{n}", now=T0, ttl=TTL))

    threads = [threading.Thread(target=start, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False] * 5 + [True]


# --- The cleanup run -------------------------------------------------------------------------------------------

def _rejected_uploads(env: Env, count: int) -> list[str]:
    add_job(env.database, "job-1")
    ids = []
    for n in range(count):
        upload_id, path = _start(env, cid=f"cid-run-{n}", data=jpeg_bytes((100 + n, 100)))  # too small: rejected
        assert env.post(path).json()["upload"]["status"] == "rejected"
        ids.append(upload_id)
    return ids


@pytest.fixture
def due(env: Env) -> Iterator[tuple[Env, list[str], Any]]:
    """Three rejected raw uploads past their quarantine, plus one verified photo."""
    ids = _rejected_uploads(env, 3)
    verified_id, path = _start(env, cid="cid-run-ok", data=jpeg_bytes(color=(9, 9, 9)))
    assert env.post(path).json()["upload"]["status"] == "verified"
    later = env.clock.now + timedelta(hours=73)
    yield env, ids, (lambda: later, verified_id)


def _run(env: Env, clock: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    return ops.run_cleanup_raw(env.database, env.storage, EvidenceLimits(), batch=kwargs.pop("batch", 200),
                               max_minutes=kwargs.pop("max_minutes", 10), clock=clock, **kwargs)


def test_a_run_reports_what_it_did_and_a_repeat_does_nothing(due: Any) -> None:
    env, ids, (clock, verified_id) = due
    code, report = _run(env, clock)
    assert code == ops.EXIT_OK and report["status"] == "ok"
    assert sorted(report["deleted"]) == sorted(ids) and report["more_due"] is False
    assert {"run_id", "started_at", "finished_at", "batch", "max_minutes"} <= set(report)
    assert set(env.storage.objects) == {_processed(verified_id)}  # verified evidence is never touched
    assert holder_of(env.database.engine, ops.CLEANUP_LOCK) is None  # the lease is released

    code, again = _run(env, clock)
    assert (code, again["deleted"], again["expired"]) == (ops.EXIT_OK, [], [])  # idempotent


def test_a_second_run_never_overlaps_the_first(due: Any) -> None:
    env, ids, (clock, _) = due
    assert acquire(env.database.engine, ops.CLEANUP_LOCK, "run-elsewhere", now=clock(), ttl=TTL)
    calls = len(env.storage.calls)
    code, report = _run(env, clock)
    assert code == ops.EXIT_LOCKED and report["status"] == "skipped_locked"
    assert report["held_by"] == "run-elsewhere" and "deleted" not in report
    assert len(env.storage.calls) == calls  # touched nothing
    assert all(_raw(i) in env.storage.objects for i in ids)
    assert holder_of(env.database.engine, ops.CLEANUP_LOCK)[0] == "run-elsewhere"  # not released by the loser


def test_a_run_stops_at_its_time_budget_and_the_next_one_continues(due: Any) -> None:
    env, ids, (clock, _) = due
    ticks = iter([0.0, 0.0, 10_000.0, 10_000.0])  # deadline set; one row handled; then out of time
    code, first = _run(env, clock, max_minutes=1, monotonic=lambda: next(ticks))
    # Rows are taken in (random) upload-id order: the one row handled may be the verified
    # upload's re-check, which deletes nothing — so at most one deletion, never all.
    assert code == ops.EXIT_OK and len(first["deleted"]) <= 1 and first["more_due"] is True
    assert len(first["deleted"]) < len(ids)
    code, second = _run(env, clock)
    assert sorted(first["deleted"] + second["deleted"]) == sorted(ids) and second["more_due"] is False


def test_a_full_batch_reports_more_due_and_repeated_runs_drain_the_work(due: Any) -> None:
    env, ids, (clock, verified_id) = due
    deleted: list[str] = []
    for _ in range(5):  # bounded: 4 due rows (3 rejected + the verified upload's re-check), 2 per run
        code, report = _run(env, clock, batch=2)
        assert code == ops.EXIT_OK and len(report["deleted"]) <= 2
        deleted += report["deleted"]
        if not report["more_due"]:
            break
    else:
        pytest.fail("more_due never cleared")
    assert sorted(deleted) == sorted(ids)
    assert set(env.storage.objects) == {_processed(verified_id)}


def test_the_lease_is_released_even_when_the_run_fails(due: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    env, _, (clock, _) = due

    def crash(*_: Any, **__: Any) -> Any:
        raise RuntimeError("database went away")

    monkeypatch.setattr(ops, "cleanup_raw_uploads", crash)
    with pytest.raises(RuntimeError):
        _run(env, clock)
    assert holder_of(env.database.engine, ops.CLEANUP_LOCK) is None


def test_a_storage_outage_is_reported_as_a_problem(due: Any) -> None:
    env, _, (clock, _) = due
    env.storage.available = False
    code, report = _run(env, clock)
    assert code == ops.EXIT_PROBLEMS and report["status"] == "problems" and report["storage_unavailable"]
    assert holder_of(env.database.engine, ops.CLEANUP_LOCK) is None
