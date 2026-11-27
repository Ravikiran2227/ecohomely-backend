"""Instant Cycle 4: alert keys, acknowledgement and escalation (preparation).
docs/instant_cycle4_contract.md §5; design: docs/cycle4_operational_alerts_escalation.md.

- `key_of(item)` = "{kind}:{job_id|reference_id|-}:{since ISO}": a new
  occurrence of the same condition gets a new key.
- Escalation (INSTANT_ALERT_ESCALATION_ENABLED): HIGH alerts that are
  unacknowledged, older than INSTANT_ALERT_ESCALATION_AFTER_MINUTES and not yet
  escalated go to INSTANT_ALERT_ONCALL_RECIPIENTS through an `AlertNotifier`.
  Only the mock exists (records `simulated`; sends nothing); production
  refuses the flag. Who is on call, which channel and after how long are
  Owner decisions — nothing here defaults them."""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.alerts.models import AlertAcknowledgement, AlertEscalation
from app.core.request_context import with_run_id

ESCALATION_LOCK = "alert-escalation"
LEASE_MARGIN = timedelta(minutes=10)
EXIT_OK, EXIT_PROBLEMS, EXIT_DISABLED, EXIT_LOCKED = 0, 1, 2, 3


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def key_of(item: Any) -> str:
    subject = item.job_id or item.reference_id or "-"
    stamp = getattr(item, "_key_since", None) or _aware(item.since).astimezone(UTC).isoformat()
    return f"{item.kind}:{subject}:{stamp}"


class AlertNotifier(Protocol):
    name: str
    real: bool

    def send(self, recipient: str, subject: str, body: str) -> bool:
        ...


class MockAlertNotifier:
    """Sends nothing. Every escalation it handles is recorded as `simulated`."""

    name = "mock"
    real = False

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []  # (recipient, subject) — for tests only

    def send(self, recipient: str, subject: str, body: str) -> bool:
        self.sent.append((recipient, subject))
        return True


def acknowledgements(db: Session) -> dict[str, AlertAcknowledgement]:
    return {a.alert_key: a for a in db.scalars(select(AlertAcknowledgement))}


def escalations(db: Session) -> dict[str, AlertEscalation]:
    return {e.alert_key: e for e in db.scalars(select(AlertEscalation))}


def escalate_due(db: Session, settings: Any, notifier: AlertNotifier, now: datetime) -> list[str]:
    """Escalate every due alert once; returns the keys escalated in this call."""
    from app.alerts.router import compute

    after = timedelta(minutes=settings.instant_alert_escalation_after_minutes)
    recipients = settings.oncall_recipients
    acked, done = acknowledgements(db), escalations(db)
    escalated: list[str] = []
    for item in compute(db, now, settings):
        key = key_of(item)
        if item.kind == "sos":  # T2-M5 (Session T2, owner-approved edit): SOS escalate by `app.sos.ops` (2 minutes)
            continue
        if item.severity != "high" or key in acked or key in done or now - _aware(item.since) < after:
            continue
        subject = f"ECOHOMELY alert: {item.kind}"
        ok = [notifier.send(r, subject, item.message) for r in recipients]
        outcome = ("sent" if notifier.real else "simulated") if all(ok) else "failed"
        db.add(AlertEscalation(alert_key=key, kind=item.kind, recipients=len(recipients), channel=notifier.name,
                               outcome=outcome, created_at=now))
        db.flush()
        escalated.append(key)
    return escalated


@with_run_id
def run_escalation(database: Any, settings: Any, notifier: AlertNotifier, *, run_id: str,
                   clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                   monotonic: Callable[[], float] = time.monotonic) -> tuple[int, dict[str, Any]]:
    from app.maintenance.lock import acquire, holder_of, release

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "alert-escalation", "run_id": run_id, "channel": notifier.name,
                              "real": notifier.real, "started_at": started.astimezone(UTC).isoformat()}
    if not settings.instant_alert_escalation_enabled:
        report.update(status="disabled")
        return EXIT_DISABLED, report
    if not acquire(database.engine, ESCALATION_LOCK, run_id, now=started, ttl=timedelta(minutes=5) + LEASE_MARGIN):
        held = holder_of(database.engine, ESCALATION_LOCK)
        report.update(status="skipped_locked", held_by=held[0] if held else None)
        return EXIT_LOCKED, report
    try:
        with database.session_factory() as s:
            escalated = escalate_due(s, settings, notifier, started)
            s.commit()
    finally:
        release(database.engine, ESCALATION_LOCK, run_id)
    report.update(status="ok", escalated=escalated, finished_at=clock().astimezone(UTC).isoformat())
    return EXIT_OK, report
