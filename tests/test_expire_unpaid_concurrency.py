"""Instant Cycle 5 / D7: expire-unpaid runs every minute, so a run that finds the lease held must say
whether that is a NORMAL concurrency skip (the holder is inside its budget) or a genuine problem
(an overdue lease: the holder crashed or is stuck). Only the latter may look like a failed execution
(`--in-progress-skip-ok`); the lease is unchanged, so nothing is ever processed twice."""

from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db.session import Database
from app.maintenance.lock import acquire, lease_of, release
from app.payments import ops
from app.payments.provider import MockPaymentProvider, ProviderPayment
from tests.conftest import TEST_DATABASE_URL
from tests.test_instant_batch_a import (  # noqa: F401 - fixtures
    ALL_ON, NOW, Clock, _book, _client, _events, _job, clock,
)

EXPIRY = timedelta(minutes=15)
BUDGET = timedelta(minutes=5)
OTHER = "run-other-holder"


@pytest.fixture
def on(seeded_database: Database, clock: Clock) -> Iterator[TestClient]:  # noqa: F811
    yield from _client(seeded_database, clock, **ALL_ON)


def _run(db: Database, clock: Clock, *, skip_ok: bool,  # noqa: F811
         provider: MockPaymentProvider | None = None) -> tuple[int, dict[str, Any]]:
    return ops.run_expire_unpaid(db, provider or MockPaymentProvider(), batch=50, max_minutes=5, clock=clock,
                                 in_progress_skip_ok=skip_ok)


def _hold(db: Database, acquired_at, *, budget: timedelta = BUDGET) -> None:  # type: ignore[no-untyped-def]
    """Another expire-unpaid run's lease, exactly as `run_expire_unpaid` takes it (budget + margin)."""
    assert acquire(db.engine, ops.EXPIRE_LOCK, OTHER, now=acquired_at, ttl=budget + ops.LEASE_MARGIN)


# --- Classification ----------------------------------------------------------------------------------------


def test_lock_state_classification() -> None:
    acquired = NOW
    held = (OTHER, acquired, acquired + BUDGET + ops.LEASE_MARGIN)
    assert ops.lock_state(None, NOW) == "released"
    assert ops.lock_state(held, acquired) == "in_progress"
    assert ops.lock_state(held, acquired + BUDGET - timedelta(seconds=1)) == "in_progress"
    assert ops.lock_state(held, acquired + BUDGET) == "overdue"  # its own budget is over
    assert ops.lock_state(held, acquired + BUDGET + ops.LEASE_MARGIN - timedelta(seconds=1)) == "overdue"


def test_the_lease_and_margin_are_unchanged() -> None:
    assert ops.LEASE_MARGIN == timedelta(minutes=10)  # 5 min budget + 10 min = the 15 min lease
    assert (ops.EXIT_OK, ops.EXIT_PROBLEMS, ops.EXIT_DISABLED, ops.EXIT_LOCKED) == (0, 1, 2, 3)


# --- Runs --------------------------------------------------------------------------------------------------


def test_default_behaviour_is_unchanged_every_skip_exits_3(on: TestClient, seeded_database: Database,
                                                          clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    _hold(seeded_database, clock.now - timedelta(seconds=30))
    code, report = _run(seeded_database, clock, skip_ok=False)
    assert (code, report["status"], report["lock_state"]) == (ops.EXIT_LOCKED, "skipped_locked", "in_progress")
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_an_in_progress_skip_is_a_success_and_touches_nothing(on: TestClient, seeded_database: Database,
                                                             clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    acquired_at = clock.now - timedelta(minutes=1)  # the previous minute's run is still working
    _hold(seeded_database, acquired_at)
    before = lease_of(seeded_database.engine, ops.EXPIRE_LOCK)
    code, report = _run(seeded_database, clock, skip_ok=True)
    assert (code, report["status"], report["lock_state"]) == (ops.EXIT_OK, "skipped_locked", "in_progress")
    assert report["held_by"] == OTHER
    assert report["lease_acquired_at"] == acquired_at.isoformat()
    assert "expired" not in report  # it processed nothing
    assert _job(seeded_database, created["id"]).status == "payment_pending"
    assert lease_of(seeded_database.engine, ops.EXPIRE_LOCK) == before  # the holder's lease is untouched


def test_an_overdue_lease_is_still_a_failure(on: TestClient, seeded_database: Database,
                                             clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    clock.now = NOW + EXPIRY
    _hold(seeded_database, clock.now - BUDGET - timedelta(minutes=2))  # crashed 7 min ago, lease not expired
    code, report = _run(seeded_database, clock, skip_ok=True)
    assert (code, report["status"], report["lock_state"]) == (ops.EXIT_LOCKED, "skipped_locked", "overdue")
    assert _job(seeded_database, created["id"]).status == "payment_pending"


def test_after_the_15_minute_lease_expires_the_next_run_takes_over(on: TestClient, seeded_database: Database,
                                                                  clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    payment_id = created["payment"]["payment_id"]
    clock.now = NOW + EXPIRY
    _hold(seeded_database, clock.now - BUDGET - ops.LEASE_MARGIN)  # expired exactly now
    code, report = _run(seeded_database, clock, skip_ok=True)
    assert (code, report["status"], report["expired"]) == (ops.EXIT_OK, "ok", [payment_id])
    assert lease_of(seeded_database.engine, ops.EXPIRE_LOCK) is None  # released at the end


class _ReentrantProvider(MockPaymentProvider):
    """While run A asks the provider about a booking, run B (the next minute) starts."""

    def __init__(self, start_second_run) -> None:  # type: ignore[no-untyped-def]
        self.start_second_run = start_second_run
        self.second: tuple[int, dict[str, Any]] | None = None

    def order_payments(self, order_id: str) -> list[ProviderPayment]:
        if self.second is None:
            self.second = self.start_second_run()
        return []


def test_overlapping_runs_never_process_a_booking_twice(on: TestClient, seeded_database: Database,
                                                        clock: Clock) -> None:  # noqa: F811
    created = _book(on).json()
    payment_id = created["payment"]["payment_id"]
    clock.now = NOW + EXPIRY
    provider = _ReentrantProvider(lambda: _run(seeded_database, clock, skip_ok=True))
    code, report = _run(seeded_database, clock, skip_ok=True, provider=provider)
    assert (code, report["expired"]) == (ops.EXIT_OK, [payment_id])
    assert provider.second is not None
    second_code, second = provider.second
    assert (second_code, second["status"], second["lock_state"]) == (ops.EXIT_OK, "skipped_locked", "in_progress")
    assert second["held_by"] == report["run_id"]
    assert _events(seeded_database, created["id"]) == ["payment_pending", "cancelled"]  # exactly once


def test_released_while_looking_counts_as_a_normal_skip(seeded_database: Database, clock: Clock,  # noqa: F811
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    clock.now = NOW
    _hold(seeded_database, NOW)
    real = lease_of

    def released_meanwhile(engine, name):  # type: ignore[no-untyped-def]
        release(engine, name, OTHER)
        return real(engine, name)

    monkeypatch.setattr("app.maintenance.lock.lease_of", released_meanwhile)
    code, report = _run(seeded_database, clock, skip_ok=True)
    assert (code, report["lock_state"], report["held_by"]) == (ops.EXIT_OK, "released", None)
    code, report = _run(seeded_database, clock, skip_ok=False)  # the lease is free now: a normal run
    assert (code, report["status"]) == (ops.EXIT_OK, "ok")


# --- Command line ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("argv", "expected"), [
    (["expire-unpaid"], False),
    (["expire-unpaid", "--in-progress-skip-ok"], True),
])
def test_the_flag_reaches_the_run(monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: bool) -> None:
    seen: dict[str, Any] = {}

    def fake_run(database, provider, **kwargs):  # type: ignore[no-untyped-def]
        seen.update(kwargs)
        return ops.EXIT_OK, {"status": "skipped_locked", "lock_state": "in_progress"}

    monkeypatch.setattr("app.core.config.get_settings",
                        lambda: SimpleNamespace(instant_payments_enabled=True, database_url=TEST_DATABASE_URL))
    monkeypatch.setattr("app.payments.provider.build_payment_provider", lambda settings: MockPaymentProvider())
    monkeypatch.setattr(ops, "run_expire_unpaid", fake_run)
    assert ops.main(argv) == ops.EXIT_OK
    assert seen["in_progress_skip_ok"] is expected
    assert (seen["batch"], seen["max_minutes"]) == (200, 5)
