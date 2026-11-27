"""Handover 10I (I-9): Session T2's week close, SOS escalation and trial reminders are scheduler tasks, each switched by
its own feature flag and runnable by the scheduler (SQLite, a fixed clock)."""

from datetime import UTC, datetime

import pytest

from app.db.session import Database
from app.scheduler import runner
from tests.conftest import make_settings

NOW = datetime(2030, 1, 9, 6, 0, tzinfo=UTC)  # a Wednesday
NEW = ("payout_week_close", "sos_escalation", "trial_reminders")
FLAG = {"payout_week_close": "instant_payouts_enabled", "sos_escalation": "instant_sos_enabled",
        "trial_reminders": "instant_notifications_enabled"}
SOS_PHONES = {"sos_oncall_phones": "+919800000901"}  # synthetic test number (G7 range)


def on(name: str):  # noqa: ANN201 - the settings with the task's flag on
    return make_settings(**{FLAG[name]: True}, **(SOS_PHONES if name == "sos_escalation" else {}))


def test_the_three_tasks_are_registered_and_each_follows_its_flag() -> None:
    tasks = {t.name: t for t in runner.TASKS}
    assert set(NEW) <= set(tasks) and set(NEW) <= set(runner.TASK_NAMES)
    off = make_settings()
    for name in NEW:
        assert not tasks[name].enabled(off), name
        assert tasks[name].enabled(on(name)), name
        assert tasks[name].interval(off) >= 10


@pytest.mark.parametrize("name", NEW)
def test_each_task_runs_on_an_empty_database(seeded_database: Database, name: str) -> None:
    task = next(t for t in runner.TASKS if t.name == name)
    code, report = task.run(seeded_database, on(name), lambda: NOW)
    assert code == 0, report
    assert report["command"] in ("payout-close-week", "sos-escalate", "trial-reminders")


def test_the_scheduler_ticks_them(seeded_database: Database) -> None:
    settings = make_settings(instant_payouts_enabled=True, instant_sos_enabled=True, instant_notifications_enabled=True,
                             **SOS_PHONES)
    scheduler = runner.Scheduler(seeded_database, settings, clock=lambda: NOW, tasks=NEW)
    assert scheduler.tick() == {name: "ok" for name in NEW}
