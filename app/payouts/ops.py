"""T2-M4: payout operations from the command line (contract E-113).

    python -m app.payouts.ops close-week [--week 2026-W47]   close one week, or every ended week with entries (oldest
                                                            first): Sunday 23:59 IST, the scheduler's job
    python -m app.payouts.ops credit-completed              credit completed jobs that have no ledger entry yet
                                                            (seeded data, jobs completed before migration 0036)

Payout holds have NO command here (REVIEW_S1 H2): a hold is proposed by a Finance officer and approved by a different
Finance approver, only through the staff routes `POST /operations/payout-holds` and `.../{ph-n}/decision`.

Needs INSTANT_PAYOUTS_ENABLED=true (exit 3 otherwise). Exit 2 for a refused request (the reason is printed), 0 on
success. Prints a JSON report; never a secret."""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

EXIT_OK, EXIT_REFUSED, EXIT_DISABLED = 0, 2, 3


def run(database: Any, settings: Any, command: str, args: argparse.Namespace,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> tuple[int, Any]:
    from app.core.errors import ApiError
    from app.earnings.ledger import credit_completed_jobs
    from app.payouts import service

    now = clock()
    session = database.session_factory()
    try:
        if command == "close-week":
            by = f"system:{args.by}" if args.by else "system:scheduler"
            if args.week:
                report: Any = [service.close_week(session, week=args.week, now=now,
                                                  minimum_minor=settings.payout_minimum_minor, closed_by=by)]
            else:
                report = service.close_ended_weeks(session, now=now, minimum_minor=settings.payout_minimum_minor,
                                                   closed_by=by)
        elif command == "credit-completed":
            report = {"credited": credit_completed_jobs(session, now=now)}
        else:
            raise ValueError(f"unknown command {command!r}")  # H2: no hold command (holds: staff routes only)
        session.commit()
        return EXIT_OK, report
    except ApiError as exc:
        session.rollback()
        return EXIT_REFUSED, {"refused": exc.details or {}, "message": exc.message}
    finally:
        session.close()


def scheduler_close_weeks(database: Any, settings: Any, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
                          ) -> tuple[int, dict[str, Any]]:
    """A scheduler task (`app.scheduler.runner.Task` shape, CR-T2-12 / I-9): close every ended week, oldest first.
    Safe to run every minute: before Sunday 23:59 IST it closes nothing. Exit 2 if a close was refused."""
    code, report = run(database, settings, "close-week", argparse.Namespace(week=None, by=None), clock)
    return code, {"command": "payout-close-week", "result": report}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.payouts.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    close = commands.add_parser("close-week", help="close ended payout weeks")
    close.add_argument("--week", default=None, help="YYYY-Www; default: every ended week with entries")
    close.add_argument("--by", default=None, help="who runs it (default: the scheduler)")
    commands.add_parser("credit-completed", help="credit completed jobs without a ledger entry")
    args = parser.parse_args(argv)

    import app.db.models  # noqa: F401 - every model, so foreign keys resolve
    from app.core.config import get_settings
    from app.db.session import Database

    settings = get_settings()
    # Crediting missed fees is also needed when the wallet (not weekly payouts) is switched on.
    wallet_backfill = args.command == "credit-completed" and settings.instant_wallet_enabled
    if not settings.instant_payouts_enabled and not wallet_backfill:
        print("INSTANT_PAYOUTS_ENABLED is not true; nothing to do.")
        return EXIT_DISABLED
    database = Database(settings.database_url)
    try:
        code, report = run(database, settings, args.command, args)
    finally:
        database.dispose()
    print(json.dumps(report, indent=2, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
