"""Instant Cycle 3: notification delivery (by hand or as a scheduled job —
nothing is scheduled).

    python -m app.notifications.ops deliver [--batch N] [--max-minutes M]

Holds the `notifications-deliver` lease (no overlap; a second run exits 3),
delivers each pending notification in its own transaction and prints one
JSON report. Exit 0 ok · 1 problems (failed deliveries) · 2 notifications
not enabled · 3 locked. With NOTIFICATION_PROVIDER=mock nothing is sent:
deliveries are reported `simulated`."""

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.notifications.provider import PushProvider
from app.core.request_context import with_run_id

logger = logging.getLogger(__name__)

DELIVER_LOCK = "notifications-deliver"
LEASE_MARGIN = timedelta(minutes=10)
EXIT_OK, EXIT_PROBLEMS, EXIT_DISABLED, EXIT_LOCKED = 0, 1, 2, 3


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


@with_run_id
def run_deliver(database: Any, provider: PushProvider, *, run_id: str, batch: int, max_minutes: int,
                clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                monotonic: Callable[[], float] = time.monotonic) -> tuple[int, dict[str, Any]]:
    from app.maintenance.lock import acquire, holder_of, release
    from app.notifications.delivery import deliver_one, due

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "deliver", "run_id": run_id, "provider": provider.name,
                              "real_push": provider.real, "started_at": _iso(started)}
    budget = timedelta(minutes=max_minutes)
    if not acquire(database.engine, DELIVER_LOCK, run_id, now=started, ttl=budget + LEASE_MARGIN):
        held = holder_of(database.engine, DELIVER_LOCK)
        report.update(status="skipped_locked", held_by=held[0] if held else None, finished_at=_iso(clock()))
        return EXIT_LOCKED, report
    deadline = monotonic() + budget.total_seconds()
    counts: dict[str, int] = {}
    error_types: dict[str, int] = {}
    try:
        with database.session_factory() as session:
            ids = due(session, batch, started)  # Cycle 4: failed ones wait for their retry time
        for notification_id in ids:
            if monotonic() >= deadline:
                break
            with database.session_factory() as session:
                try:
                    outcome = deliver_one(session, notification_id, provider, clock())
                    session.commit()
                except Exception as exc:  # noqa: BLE001 - reported, rolled back, retried next run
                    session.rollback()
                    outcome = "error"
                    # The type only: an exception message may carry a token or personal data.
                    error_types[type(exc).__name__] = error_types.get(type(exc).__name__, 0) + 1
                    logger.exception("notification delivery failed: %s", notification_id)
            counts[outcome] = counts.get(outcome, 0) + 1
    finally:
        release(database.engine, DELIVER_LOCK, run_id)
    problems = bool(counts.get("failed") or counts.get("error"))
    report.update(status="problems" if problems else "ok", outcomes=counts, finished_at=_iso(clock()))
    if error_types:
        report["error_types"] = error_types
    return (EXIT_PROBLEMS if problems else EXIT_OK), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.notifications.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    deliver = commands.add_parser("deliver", help="deliver pending notifications")
    deliver.add_argument("--batch", type=int, choices=range(1, 1001), metavar="1-1000", default=200)
    deliver.add_argument("--max-minutes", type=int, choices=range(1, 31), metavar="1-30", default=5)
    args = parser.parse_args(argv)

    # A standalone process: register every model so foreign keys across modules
    # (e.g. notifications.job_id -> jobs) resolve at flush.
    import app.db.models  # noqa: F401
    from app.core.config import get_settings
    from app.db.session import Database
    from app.notifications.provider import build_push_provider

    settings = get_settings()
    _configure_cli_logging(settings)
    if not settings.instant_notifications_enabled:
        print("INSTANT_NOTIFICATIONS_ENABLED is not true; nothing to do.")
        return EXIT_DISABLED
    database = Database(settings.database_url)
    try:
        code, report = run_deliver(database, build_push_provider(settings), batch=args.batch,
                                   max_minutes=args.max_minutes)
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
