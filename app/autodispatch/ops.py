"""Instant Cycle 3: the automated dispatch sweep (by hand or scheduled —
nothing is scheduled; go-live: every minute).

    python -m app.autodispatch.ops run [--batch N] [--max-minutes M]

Lease `auto-dispatch` (no overlap; exit 3 when held). Expires due offers
(reopening their jobs), then offers each dispatchable job to its top-ranked
candidate (`app/autodispatch/service.py`). One JSON report; exit 0 ok ·
1 problems (a job failed) · 2 INSTANT_AUTO_DISPATCH_ENABLED off · 3 locked.
Job notifications are written when INSTANT_NOTIFICATIONS_ENABLED is on."""

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.request_context import with_run_id

DISPATCH_LOCK = "auto-dispatch"
LEASE_MARGIN = timedelta(minutes=10)
EXIT_OK, EXIT_PROBLEMS, EXIT_DISABLED, EXIT_LOCKED = 0, 1, 2, 3


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


@with_run_id
def run_auto_dispatch(database: Any, *, run_id: str, offer_ttl_minutes: int, max_attempts: int, batch: int,
                      max_minutes: int, notifications: bool = False, onboarding_rules: bool = False,
                      conflict_buffer_minutes: int | None = None, team_min_active_members: int = 1,
                      clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                      monotonic: Callable[[], float] = time.monotonic) -> tuple[int, dict[str, Any]]:
    from app.autodispatch.service import dispatch_one, dispatchable_jobs, due_reconciliations, reconcile_one
    from app.maintenance.lock import acquire, holder_of, release
    from app.notifications.service import NOTIFICATIONS_SESSION_FLAG

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "auto-dispatch", "run_id": run_id, "started_at": _iso(started),
                              "offer_ttl_minutes": offer_ttl_minutes, "max_attempts": max_attempts}
    budget = timedelta(minutes=max_minutes)
    if not acquire(database.engine, DISPATCH_LOCK, run_id, now=started, ttl=budget + LEASE_MARGIN):
        held = holder_of(database.engine, DISPATCH_LOCK)
        report.update(status="skipped_locked", held_by=held[0] if held else None, finished_at=_iso(clock()))
        return EXIT_LOCKED, report
    deadline = monotonic() + budget.total_seconds()
    results: dict[str, list[str]] = {"reconciled": [], "offered": [], "no_candidate": [], "skipped": [],
                                     "attempt_limit": [], "failed": []}

    def session() -> Any:
        s = database.session_factory()
        s.info[NOTIFICATIONS_SESSION_FLAG] = notifications
        return s

    try:
        with session() as s:
            due = due_reconciliations(s, started, batch)
        for job_id in due:
            if monotonic() >= deadline:
                break
            with session() as s:
                try:
                    if reconcile_one(s, job_id, clock()):  # commits itself when it changed anything
                        results["reconciled"].append(job_id)
                except Exception:  # noqa: BLE001
                    s.rollback()
                    results["failed"].append(job_id)
        with session() as s:
            candidates = dispatchable_jobs(s, batch)
        for job_id in candidates:
            if monotonic() >= deadline:
                break
            with session() as s:
                try:
                    outcome = dispatch_one(s, run_id, job_id, clock(), offer_ttl=timedelta(minutes=offer_ttl_minutes),
                                           max_attempts=max_attempts, onboarding_rules=onboarding_rules,
                                           conflict_buffer=None if conflict_buffer_minutes is None
                                           else timedelta(minutes=conflict_buffer_minutes),
                                           team_min_active_members=team_min_active_members)
                    s.commit()
                except Exception:  # noqa: BLE001 - reported, rolled back, retried by the next run
                    s.rollback()
                    outcome = "failed"
            results.setdefault(outcome, []).append(job_id)
    finally:
        release(database.engine, DISPATCH_LOCK, run_id)
    problems = bool(results["failed"])
    report.update(status="problems" if problems else "ok", **results, finished_at=_iso(clock()))
    return (EXIT_PROBLEMS if problems else EXIT_OK), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.autodispatch.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="expire due offers and offer dispatchable jobs")
    run.add_argument("--batch", type=int, choices=range(1, 1001), metavar="1-1000", default=200)
    run.add_argument("--max-minutes", type=int, choices=range(1, 31), metavar="1-30", default=5)
    args = parser.parse_args(argv)

    # A standalone process: register every model so foreign keys across modules
    # (e.g. notifications.job_id -> jobs) resolve at flush.
    import app.db.models  # noqa: F401
    from app.core.config import get_settings
    from app.db.session import Database

    settings = get_settings()
    _configure_cli_logging(settings)
    if not settings.instant_auto_dispatch_enabled:
        print("INSTANT_AUTO_DISPATCH_ENABLED is not true; nothing to do.")
        return EXIT_DISABLED
    database = Database(settings.database_url)
    try:
        code, report = run_auto_dispatch(database, offer_ttl_minutes=settings.instant_offer_ttl_minutes,
                                         max_attempts=settings.instant_auto_dispatch_max_attempts, batch=args.batch,
                                         max_minutes=args.max_minutes,
                                         onboarding_rules=settings.instant_gates_enforced,
                                         conflict_buffer_minutes=settings.instant_schedule_conflict_buffer_minutes,
                                         team_min_active_members=settings.team_min_active_members,
                                       notifications=settings.instant_notifications_enabled)
    finally:
        database.dispose()
    print(json.dumps(report, indent=2))
    return code



def _configure_cli_logging(settings: Any) -> None:
    """Instant Cycle 6 WS3: LOG_FORMAT applies to this command too (logs on
    stderr; the JSON report on stdout is unchanged)."""
    from app.core.logging import configure_logging

    configure_logging(getattr(settings, "log_level", "INFO"), getattr(settings, "log_format", "text"), service="cli",
                      environment=getattr(settings, "app_env", None),
                      deployment=getattr(settings, "deployment_env", None))


if __name__ == "__main__":
    sys.exit(main())
