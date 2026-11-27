"""Instant Cycle 2: operational payment commands (run by hand or as a
scheduled job — nothing here is scheduled).

    python -m app.payments.ops expire-unpaid [--batch N] [--max-minutes M]

`expire-unpaid` (Owner decision: unpaid bookings expire after
INSTANT_PAYMENT_EXPIRY_MINUTES, default 15) cancels every booking whose
order is still unpaid past its `expires_at`, after asking the provider
whether it was paid after all (`app/payments/expiry.py`). Fit for a
scheduled job, like the evidence maintenance commands:
- it holds a database lease (`maintenance_locks`), so two runs never
  overlap; a second run exits 3 without touching anything;
- each booking is its own transaction; one that fails is rolled back,
  reported and left for the next run;
- it prints one JSON report and exits 0 done · 1 problems to look at
  (failures, provider unreachable) · 2 payments not enabled · 3 locked.

Instant Cycle 5 / D7: the scheduled job runs every minute, so a run that
finds the lease held is usually just a NORMAL concurrency skip. The report
says which kind of skip it is (`lock_state`):
- `in_progress`: the holder is still inside its own time budget (it took
  the lease at most `--max-minutes` ago), or it released the lease while
  this run was looking (`released`). Nothing is wrong: the holder does
  the work, and the next minute's run picks up whatever is left.
- `overdue`: the holder is past its budget but its lease (budget + 10 min
  margin) has not expired, so it crashed or is stuck. That IS a failure to
  look at.
By default every skip still exits 3 (unchanged). With `--in-progress-skip-ok`
(the scheduled job uses it), an `in_progress` or `released` skip exits 0,
while `overdue` still exits 3. So the platform reports only genuine
failures. The lease itself is unchanged: a skipped run never takes it,
so two runs still never overlap and nothing is processed twice.

Settings come from the environment / `.env` exactly as for the API (so
DATABASE_URL must name the intended database)."""

import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.payments.provider import PaymentProvider
from app.core.request_context import with_run_id

EXPIRE_LOCK = "payments-expire-unpaid"
MAX_BATCH = 1_000
MAX_MINUTES = 30
LEASE_MARGIN = timedelta(minutes=10)
EXIT_OK, EXIT_PROBLEMS, EXIT_DISABLED, EXIT_LOCKED = 0, 1, 2, 3


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


@with_run_id
def run_expire_unpaid(database: Any, provider: PaymentProvider, *, run_id: str, batch: int,
                      max_minutes: int,
                      clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                      monotonic: Callable[[], float] = time.monotonic,
                      in_progress_skip_ok: bool = False) -> tuple[int, dict[str, Any]]:
    """One bounded, non-overlapping expiry run: (exit code, JSON report)."""
    from app.maintenance.lock import acquire, lease_of, release
    from app.payments.expiry import due, expire_one

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "expire-unpaid", "run_id": run_id, "started_at": _iso(started),
                              "batch": batch, "max_minutes": max_minutes}
    budget = timedelta(minutes=max_minutes)
    if not acquire(database.engine, EXPIRE_LOCK, run_id, now=started, ttl=budget + LEASE_MARGIN):
        held = lease_of(database.engine, EXPIRE_LOCK)
        state = lock_state(held, started)
        report.update(status="skipped_locked", lock_state=state, held_by=held[0] if held else None,
                      lease_acquired_at=_iso(held[1]) if held else None,
                      lease_expires_at=_iso(held[2]) if held else None, finished_at=_iso(clock()))
        return (EXIT_OK if in_progress_skip_ok and state != "overdue" else EXIT_LOCKED), report
    deadline = monotonic() + budget.total_seconds()
    results: dict[str, list[str]] = {"expired": [], "captured": [], "skipped": [], "provider_unavailable": [],
                                     "failed": []}
    try:
        with database.session_factory() as session:
            payment_ids = due(session, started, batch)
        for payment_id in payment_ids:
            if monotonic() >= deadline:
                break
            with database.session_factory() as session:
                try:
                    outcome = expire_one(session, payment_id, clock(), provider)
                    session.commit()
                except Exception:  # noqa: BLE001 - reported, rolled back, retried by the next run
                    session.rollback()
                    outcome = "failed"
            results[outcome].append(payment_id)
        more_due = len(payment_ids) == batch or sum(map(len, results.values())) < len(payment_ids)
    finally:
        release(database.engine, EXPIRE_LOCK, run_id)
    problems = bool(results["failed"] or results["provider_unavailable"])
    report.update(status="problems" if problems else "ok", **{k: v for k, v in results.items()},
                  more_due=more_due, finished_at=_iso(clock()))
    return (EXIT_PROBLEMS if problems else EXIT_OK), report


def lock_state(held: tuple[str, datetime, datetime] | None, now: datetime) -> str:
    """Why a run found the lease held (Cycle 5 / D7):
    - `released`: gone by the time we looked; the holder just finished.
    - `in_progress`: the holder is inside its own time budget. Every expire-unpaid run
      leases for budget + LEASE_MARGIN, so its budget ends at expires_at - LEASE_MARGIN.
    - `overdue`: past that budget but not yet expired; the holder crashed or is stuck."""
    if held is None:
        return "released"
    return "in_progress" if now < held[2] - LEASE_MARGIN else "overdue"


def _bounded(maximum: int):  # type: ignore[no-untyped-def]
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{raw!r} is not a whole number") from None
        if not 1 <= value <= maximum:
            raise argparse.ArgumentTypeError(f"must be between 1 and {maximum}")
        return value
    return parse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.payments.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    expire = commands.add_parser("expire-unpaid", help="cancel bookings whose order expired unpaid")
    expire.add_argument("--batch", type=_bounded(MAX_BATCH), default=200)
    expire.add_argument("--max-minutes", type=_bounded(MAX_MINUTES), default=5)
    expire.add_argument("--in-progress-skip-ok", action="store_true",
                        help="exit 0, not 3, when another run holds the lease within its time budget "
                             "(a normal concurrency skip); an overdue lease still exits 3")
    args = parser.parse_args(argv)

    from app.core.config import get_settings
    from app.db.session import Database
    from app.payments.provider import build_payment_provider

    settings = get_settings()
    _configure_cli_logging(settings)
    if not settings.instant_payments_enabled:
        print("INSTANT_PAYMENTS_ENABLED is not true; nothing to do.")
        return EXIT_DISABLED
    database = Database(settings.database_url)
    try:
        code, report = run_expire_unpaid(database, build_payment_provider(settings), batch=args.batch,
                                         max_minutes=args.max_minutes,
                                         in_progress_skip_ok=args.in_progress_skip_ok)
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
