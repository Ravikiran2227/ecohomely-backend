"""T2-M5: SOS escalation from the command line / scheduler (contract S14: acknowledge within 2 minutes, then on-call SMS).

    python -m app.sos.ops escalate     every open SOS older than SOS_ACK_MINUTES, not escalated yet: a mock SMS to
                                       each SOS_ONCALL_PHONES number, once (run it every minute); and (H5) every SOS
                                       still not closed 2 hours after it was raised: a mock SMS to each
                                       SOS_OPS_HEAD_PHONES number, once, plus a board alert

Needs INSTANT_SOS_ENABLED=true (exit 3 otherwise). Prints a JSON report (SOS ids only, no phone numbers)."""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

EXIT_OK, EXIT_DISABLED = 0, 3


def run_escalate(database: Any, settings: Any, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
                 ) -> tuple[int, dict[str, Any]]:
    from app.sos.service import alert_open_too_long, escalate_due

    now = clock()
    ops_head = tuple(p.strip() for p in (getattr(settings, "sos_ops_head_phones", "") or "").split(",") if p.strip())
    with database.session_factory() as session:
        escalated = escalate_due(session, now=now, ack_minutes=settings.sos_ack_minutes,
                                 oncall_phones=settings.sos_oncall_phone_list)
        open_too_long = alert_open_too_long(session, now=now, ops_head_phones=ops_head)
        session.commit()
    return EXIT_OK, {"command": "sos-escalate", "at": now.isoformat(), "escalated": escalated,
                     "open_too_long": open_too_long}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.sos.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("escalate", help="escalate unacknowledged SOS to on-call")
    parser.parse_args(argv)

    import app.db.models  # noqa: F401 - every model, so foreign keys resolve
    from app.core.config import get_settings
    from app.db.session import Database

    settings = get_settings()
    if not settings.instant_sos_enabled:
        print("INSTANT_SOS_ENABLED is not true; nothing to do.")
        return EXIT_DISABLED
    database = Database(settings.database_url)
    try:
        code, report = run_escalate(database, settings)
    finally:
        database.dispose()
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
