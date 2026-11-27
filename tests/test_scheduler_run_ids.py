"""Instant Cycle 6 WS3 Part A (C): one run id per scheduled task execution.

The scheduler makes one `run-<hex>` id per task execution and binds it (with
`task` and `scheduler_instance`) in the log context; the task's lease holder,
its JSON report, `dispatch_attempts.run_id` and every log line use that one
id. Standalone runs still make their own. Start/finish lines are INFO
(O-WS3-5). Timing, backoff, heartbeats and statuses are unchanged (the
Cycle 4 scheduler tests still pass untouched)."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.maintenance.lock as lock
from app.autodispatch.models import DispatchAttempt
from app.autodispatch.ops import run_auto_dispatch
from app.core.request_context import current_context, log_context, run_id_var
from app.db.session import Database
from app.notifications.ops import run_deliver
from app.notifications.provider import build_push_provider
from app.scheduler import runner
from app.scheduler.models import SchedulerHeartbeat
from app.scheduler.runner import EXIT_OK, Scheduler, Task, run_offer_expiry
from tests.conftest import make_settings, schedule_every_day

NOW = datetime(2026, 11, 12, 6, 0, tzinfo=UTC)


@pytest.fixture
def holders(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every (lease name, holder) acquired, through the real `acquire`."""
    seen: list[tuple[str, str]] = []
    real = lock.acquire

    def acquire(engine: Any, name: str, holder: str, **kw: Any) -> bool:
        seen.append((name, holder))
        return real(engine, name, holder, **kw)

    monkeypatch.setattr(lock, "acquire", acquire)
    return seen


def _recording(task: Task, reports: list[dict[str, Any]]) -> Task:
    def run(database: Any, settings: Any, clock: Any) -> tuple[int, dict[str, Any]]:
        code, report = task.run(database, settings, clock)
        reports.append(report)
        return code, report
    return Task(task.name, task.enabled, task.interval, run)


def _task(name: str) -> Task:
    return next(t for t in runner.TASKS if t.name == name)


def _scheduler_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "app.scheduler.runner"]


def test_one_run_id_flows_through_logs_lease_report_and_dispatch_attempts(
        seeded_database: Database, holders: list[tuple[str, str]], caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    schedule_every_day(seeded_database, "w-1001", "w-2002")
    real_now = datetime.now(UTC)
    settings = make_settings(instant_scheduler_enabled=True, instant_auto_dispatch_enabled=True)
    reports: list[dict[str, Any]] = []
    scheduler = Scheduler(seeded_database, settings, clock=lambda: real_now, instance_id="sch-runid",
                          registry=(_recording(_task("auto_dispatch"), reports),), tasks=("auto_dispatch",))
    assert scheduler.tick() == {"auto_dispatch": "ok"}

    run_id = reports[0]["run_id"]
    assert run_id.startswith("run-") and len(run_id) == 36
    assert reports[0]["offered"] == ["job-1005"]
    assert holders == [("auto-dispatch", run_id)]  # the lease holder
    with seeded_database.session_factory() as s:
        attempts = list(s.scalars(select(DispatchAttempt)))
    assert attempts and {a.run_id for a in attempts} == {run_id}  # dispatch_attempts.run_id
    records = _scheduler_records(caplog)
    messages = [r.getMessage() for r in records]
    assert messages[0] == "scheduler task auto_dispatch started"
    assert messages[-1].startswith("scheduler task auto_dispatch finished: ok in ")
    assert all(r.levelno == logging.INFO for r in records)
    for r in records:  # every scheduler line of this execution carries the same context
        assert (r.run_id, r.task, r.scheduler_instance) == (run_id, "auto_dispatch", "sch-runid")  # type: ignore[attr-defined]
    assert current_context() == {}  # nothing leaks after the task


def test_every_log_line_of_a_failing_task_carries_its_run_id(seeded_database: Database,
                                                             caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    seen: list[str | None] = []
    task_logger = logging.getLogger("tests.task")

    def run(database: Any, settings: Any, clock: Any) -> tuple[int, dict[str, Any]]:
        seen.append(run_id_var.get())
        task_logger.warning("working")
        raise RuntimeError("secret detail never stored")

    settings = make_settings(instant_scheduler_enabled=True)
    scheduler = Scheduler(seeded_database, settings, clock=lambda: NOW, instance_id="sch-fail",
                          registry=(Task("flaky", lambda s: True, lambda s: 60, run),), tasks=("flaky",))
    assert scheduler.tick() == {"flaky": "error"}
    run_id = seen[0]
    assert run_id and run_id.startswith("run-")
    relevant = [r for r in caplog.records if r.name in ("tests.task", "app.scheduler.runner")]
    assert [r.getMessage() for r in relevant] == [
        "scheduler task flaky started", "working", "scheduler task flaky failed",
        "scheduler task flaky finished: error in " + relevant[-1].getMessage().split(" in ", 1)[1]]
    assert {r.run_id for r in relevant} == {run_id}  # type: ignore[attr-defined]
    assert relevant[2].exc_info is not None and relevant[2].levelno == logging.ERROR
    finished = relevant[-1]
    assert finished.fields["status"] == "error" and finished.fields["error_type"] == "RuntimeError"  # type: ignore[attr-defined]
    beat = _beat(seeded_database, "flaky")
    assert beat.last_error_type == "RuntimeError" and "secret" not in str(vars(beat))


def test_each_execution_gets_a_new_run_id_and_timing_is_unchanged(seeded_database: Database) -> None:
    seen: list[str | None] = []

    def run(database: Any, settings: Any, clock: Any) -> tuple[int, dict[str, Any]]:
        seen.append(run_id_var.get())
        return EXIT_OK, {}

    clock = {"now": NOW}
    settings = make_settings(instant_scheduler_enabled=True)
    scheduler = Scheduler(seeded_database, settings, clock=lambda: clock["now"], instance_id="sch-twice",
                          registry=(Task("t", lambda s: True, lambda s: 60, run),), tasks=("t",))
    assert scheduler.tick() == {"t": "ok"}
    assert _beat(seeded_database, "t").next_run_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=60)
    assert scheduler.tick() == {}  # not due: the interval is unchanged
    clock["now"] = NOW + timedelta(seconds=60)
    assert scheduler.tick() == {"t": "ok"}
    assert len(seen) == 2 and len(set(seen)) == 2 and all(s and s.startswith("run-") for s in seen)
    assert run_id_var.get() is None


def test_the_scheduler_hands_its_run_id_to_every_registered_task(seeded_database: Database,
                                                                  holders: list[tuple[str, str]]) -> None:
    """offer_expiry, deliver and alert_escalation: report run_id == lease holder == the scheduler's id."""
    settings = make_settings(instant_scheduler_enabled=True, instant_notifications_enabled=True,
                             instant_alert_escalation_enabled=True, instant_alert_escalation_after_minutes=15,
                             instant_alert_oncall_recipients="oncall-a,oncall-b")
    for name in ("offer_expiry", "deliver", "alert_escalation"):
        holders.clear()
        reports: list[dict[str, Any]] = []
        bound: list[str | None] = []
        task = _recording(_task(name), reports)

        def run(database: Any, s: Any, clock: Any, task: Task = task) -> tuple[int, dict[str, Any]]:
            bound.append(run_id_var.get())
            return task.run(database, s, clock)

        scheduler = Scheduler(seeded_database, settings, clock=lambda: datetime.now(UTC), instance_id="sch-all",
                              registry=(Task(name, lambda s: True, task.interval, run),), tasks=(name,))
        assert scheduler.tick() == {name: "ok"}, name
        assert reports, name
        assert reports[0]["run_id"] == bound[0], name
        if holders:  # every task that took its lease used the same id
            assert {h for _, h in holders} == {bound[0]}, name


def test_standalone_runs_make_their_own_run_ids(seeded_database: Database, holders: list[tuple[str, str]]) -> None:
    real_now = datetime.now(UTC)
    first = run_offer_expiry(seeded_database, batch=10, max_minutes=1, clock=lambda: real_now)[1]["run_id"]
    second = run_auto_dispatch(seeded_database, offer_ttl_minutes=10, max_attempts=5, batch=10, max_minutes=1,
                               clock=lambda: real_now)[1]["run_id"]
    third = run_deliver(seeded_database, build_push_provider(make_settings()), batch=10, max_minutes=1)[1]["run_id"]
    ids = [first, second, third]
    assert len(set(ids)) == 3 and all(i.startswith("run-") and len(i) == 36 for i in ids)
    assert [h for _, h in holders] == ids  # each lease held under its own run id
    assert run_id_var.get() is None


def test_an_explicit_or_bound_run_id_is_reused(seeded_database: Database, holders: list[tuple[str, str]]) -> None:
    real_now = datetime.now(UTC)
    explicit = run_offer_expiry(seeded_database, batch=10, max_minutes=1, clock=lambda: real_now,
                                run_id="run-explicit-0001")[1]
    assert explicit["run_id"] == "run-explicit-0001"
    with log_context(run_id="run-bound-0002"):
        bound = run_offer_expiry(seeded_database, batch=10, max_minutes=1, clock=lambda: real_now)[1]
    assert bound["run_id"] == "run-bound-0002"
    assert [h for _, h in holders] == ["run-explicit-0001", "run-bound-0002"]


def test_a_tick_failure_line_names_the_scheduler_instance(seeded_database: Database,
                                                         caplog: pytest.LogCaptureFixture) -> None:
    settings = make_settings(instant_scheduler_enabled=True)
    scheduler = Scheduler(seeded_database, settings, clock=lambda: NOW, registry=(), instance_id="sch-outage")
    calls: list[int] = []

    def tick() -> dict[str, str]:
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("database unreachable at 10.1.2.3")
        scheduler.stop()
        return {}

    scheduler.tick = tick  # type: ignore[method-assign]
    caplog.set_level(logging.INFO)
    scheduler.run_forever(sleep=lambda _: None, poll_seconds=1.0)
    failure = [r for r in caplog.records if r.getMessage().startswith("scheduler tick failed")]
    assert failure and failure[0].scheduler_instance == "sch-outage"  # type: ignore[attr-defined]
    assert "10.1.2.3" not in failure[0].getMessage()  # type only, as before


def test_main_once_exit_codes_are_unchanged(monkeypatch: pytest.MonkeyPatch, seeded_database: Database) -> None:
    """`--once`: 0 when every due task is ok, 1 when one has problems; 2 with the flag off (Cycle 4)."""
    from app.core import config

    outcomes = iter([EXIT_OK, 1])

    def run(database: Any, settings: Any, clock: Any) -> tuple[int, dict[str, Any]]:
        return next(outcomes), {}

    registry = (Task("t", lambda s: True, lambda s: 0, run),)

    class OneTaskScheduler(runner.Scheduler):
        def __init__(self, database: Any, settings: Any, *, tasks: tuple[str, ...] | None = None) -> None:
            super().__init__(database, settings, tasks=tasks, registry=registry)

    monkeypatch.setattr(runner, "TASK_NAMES", ("t",))
    monkeypatch.setattr(runner, "Scheduler", OneTaskScheduler)
    settings = make_settings(instant_scheduler_enabled=True)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr("app.db.session.Database", lambda url: _NoDispose(seeded_database))
    assert runner.main(["run", "--once", "--tasks", "t"]) == 0
    assert runner.main(["run", "--once", "--tasks", "t"]) == 1
    monkeypatch.setattr(config, "get_settings", lambda: make_settings(instant_scheduler_enabled=False))
    assert runner.main(["run", "--once"]) == 2


class _NoDispose:
    def __init__(self, database: Database) -> None:
        self._database = database

    def __getattr__(self, name: str) -> Any:
        return getattr(self._database, name)

    def dispose(self) -> None:
        pass


def _beat(database: Database, task: str) -> SchedulerHeartbeat:
    with database.session_factory() as s:
        row = s.get(SchedulerHeartbeat, task)
        assert row is not None
        s.expunge(row)
        return row
