"""Instant Cycle 4: one scheduler process for the automated operations
(docs/instant_cycle4_contract.md §4; INSTANT_SCHEDULER_ENABLED).

    python -m app.scheduler run [--once] [--tasks offer_expiry,auto_dispatch,deliver,alert_escalation]

Tasks reuse the Cycle 3 runs (each under its own lease in `maintenance_locks`):
- offer_expiry      expire overdue offers, reopen their jobs   (always, with the scheduler)
- auto_dispatch     Cycle 3 run_auto_dispatch                   (INSTANT_AUTO_DISPATCH_ENABLED)
- deliver           Cycle 3 run_deliver (+ Cycle 4 tracking)    (INSTANT_NOTIFICATIONS_ENABLED)
- alert_escalation  §5.3 escalation (mock notifier only)        (INSTANT_ALERT_ESCALATION_ENABLED)

Retry: a task that errors or reports problems runs again after
min(interval × 2^failures, 900 s). One task's failure never stops another.
Safe restart: leases make a second instance skip a running task; a crash
leaves at most one lease, which expires; every task re-reads state and is
idempotent; SIGINT/SIGTERM stop after the current task. Heartbeats
(`scheduler_heartbeats`) record each task's last run for monitoring."""

import argparse
import logging
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.scheduler.models import SchedulerHeartbeat, TaskStatus
from app.core.request_context import log_context, run_id_var, with_run_id

logger = logging.getLogger(__name__)

EXIT_OK, EXIT_PROBLEMS, EXIT_DISABLED, EXIT_LOCKED = 0, 1, 2, 3
MAX_BACKOFF_SECONDS = 900
OFFER_EXPIRY_LOCK = "offer-expiry"
LEASE_MARGIN = timedelta(minutes=10)
TaskRun = Callable[[Any, Any, Callable[[], datetime]], tuple[int, dict[str, Any]]]


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


# --- Task implementations --------------------------------------------------------------------------------------


@with_run_id
def run_offer_expiry(database: Any, *, run_id: str, batch: int, max_minutes: int, notifications: bool = False,
                     clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                     monotonic: Callable[[], float] = time.monotonic) -> tuple[int, dict[str, Any]]:
    """Expire overdue offers and reopen their jobs (Cycle 3 `reconcile_one`), without dispatching."""
    from app.autodispatch.service import due_reconciliations, reconcile_one
    from app.maintenance.lock import acquire, holder_of, release
    from app.notifications.service import NOTIFICATIONS_SESSION_FLAG

    started = clock()  # run_id: the lease holder (`with_run_id`)
    report: dict[str, Any] = {"command": "offer-expiry", "run_id": run_id, "started_at": _iso(started)}
    budget = timedelta(minutes=max_minutes)
    if not acquire(database.engine, OFFER_EXPIRY_LOCK, run_id, now=started, ttl=budget + LEASE_MARGIN):
        held = holder_of(database.engine, OFFER_EXPIRY_LOCK)
        report.update(status="skipped_locked", held_by=held[0] if held else None, finished_at=_iso(clock()))
        return EXIT_LOCKED, report
    deadline = monotonic() + budget.total_seconds()
    reconciled: list[str] = []
    failed: list[str] = []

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
                    if reconcile_one(s, job_id, clock()):
                        reconciled.append(job_id)
                except Exception:  # noqa: BLE001 - rolled back, retried next run
                    s.rollback()
                    failed.append(job_id)
    finally:
        release(database.engine, OFFER_EXPIRY_LOCK, run_id)
    report.update(status="problems" if failed else "ok", reconciled=reconciled, failed=failed,
                  finished_at=_iso(clock()))
    return (EXIT_PROBLEMS if failed else EXIT_OK), report


def _offer_expiry(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    return run_offer_expiry(database, batch=200, max_minutes=5, notifications=settings.instant_notifications_enabled,
                            clock=clock, run_id=run_id_var.get())


def _auto_dispatch(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    from app.autodispatch.ops import run_auto_dispatch

    return run_auto_dispatch(database, offer_ttl_minutes=settings.instant_offer_ttl_minutes,
                             max_attempts=settings.instant_auto_dispatch_max_attempts, batch=50, max_minutes=5,
                             onboarding_rules=settings.instant_gates_enforced,
                             conflict_buffer_minutes=settings.instant_schedule_conflict_buffer_minutes,
                             team_min_active_members=settings.team_min_active_members,
                             notifications=settings.instant_notifications_enabled, clock=clock,
                             run_id=run_id_var.get())


def _deliver(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    from app.notifications.ops import run_deliver
    from app.notifications.provider import build_push_provider

    return run_deliver(database, build_push_provider(settings), batch=200, max_minutes=5, clock=clock,
                       run_id=run_id_var.get())


def _alert_escalation(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    from app.alerts.escalation import MockAlertNotifier, run_escalation

    return run_escalation(database, settings, MockAlertNotifier(), clock=clock, run_id=run_id_var.get())


def _payment_expiry(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """T-M1b: the unpaid-advance expiry (15 min, `payment_expired`) as a scheduler task."""
    from app.payments.ops import run_expire_unpaid
    from app.payments.provider import build_payment_provider

    return run_expire_unpaid(database, build_payment_provider(settings), run_id=run_id_var.get() or "scheduler",
                             batch=50, max_minutes=5, clock=clock, in_progress_skip_ok=True)


def _no_partner_cancel(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """T-M1b (D1): cancel unassigned ASAP bookings 15 minutes after dispatch starts, with a full refund."""
    from app.alerts.escalation import EXIT_OK, EXIT_PROBLEMS
    from app.cancellations.no_partner import run
    from app.payments.provider import build_payment_provider

    # S1-T2: with scheduled bookings on, also an unassigned SCHEDULED job INSTANT_SCHEDULED_NO_PARTNER_CANCEL_MINUTES
    # (60) before its start (full refund, the same cancel path).
    before = (settings.instant_scheduled_no_partner_cancel_minutes
              if settings.instant_scheduled_booking_enabled else None)
    result = run(database, build_payment_provider(settings), minutes=settings.instant_no_partner_cancel_minutes,
                 now=clock(), scheduled_minutes_before=before)
    report: dict[str, Any] = {"command": "no-partner-cancel", "run_id": run_id_var.get(), **result}
    return (EXIT_PROBLEMS if result["failed"] else EXIT_OK), report


def _scheduled_release(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """S1-T2: VALIDATED scheduled jobs enter the Dispatch Queue INSTANT_SCHEDULED_RELEASE_HOURS (24) before start."""
    from datetime import timedelta

    from app.alerts.escalation import EXIT_OK
    from app.customers.service import release_due_scheduled_jobs

    result = release_due_scheduled_jobs(database, clock(), timedelta(hours=settings.instant_scheduled_release_hours))
    return EXIT_OK, {"command": "scheduled-release", "run_id": run_id_var.get(), **result}


def _subscription_expiry(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """S1-T3: subscriptions past their period end (and trials past their end) -> expired; stale orders -> expired."""
    from app.alerts.escalation import EXIT_OK
    from app.subscriptions.service import expire

    return EXIT_OK, {"command": "subscription-expiry", "run_id": run_id_var.get(), **expire(database, clock())}


def _team_invite_expiry(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """S1-T3: pending team invites past TEAM_INVITE_TTL_HOURS -> expired (audited)."""
    from app.alerts.escalation import EXIT_OK
    from app.teams.service import expire_invites

    return EXIT_OK, {"command": "team-invite-expiry", "run_id": run_id_var.get(), **expire_invites(database, clock())}


def _tolet_expiry(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """S1-T4: one `tolet.expired` outbox event per listing whose paid period ended; stale ToLet orders -> expired."""
    from app.alerts.escalation import EXIT_OK
    from app.tolet.service import expire

    return EXIT_OK, {"command": "tolet-expiry", "run_id": run_id_var.get(), **expire(database, clock())}


def _reconciliation_daily(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """S1-T5: after RECONCILIATION_DAILY_HOUR_IST, reconcile the previous IST day (scope `all`) once."""
    from app.alerts.escalation import EXIT_OK
    from app.reconciliation.service import daily

    return EXIT_OK, {"command": "reconciliation-daily", "run_id": run_id_var.get(), **daily(database, settings, clock())}


def _kpi_snapshot(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """S1-T5: after KPI_SNAPSHOT_HOUR_IST, the KPI snapshots of the periods ending today 00:00 IST, once."""
    from app.alerts.escalation import EXIT_OK
    from app.reconciliation.kpis import daily

    return EXIT_OK, {"command": "kpi-snapshot", "run_id": run_id_var.get(), **daily(database, settings, clock())}


def _service_area_alert(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """T-M1a: alerts the configured owner address once per emergency suspension still unconfirmed after 24 hours.
    The suspension stays; the notifier is the mock (nothing is sent). A failed send is retried next run."""
    from app.alerts.escalation import EXIT_OK, EXIT_PROBLEMS, MockAlertNotifier
    from app.service_area.status import escalate_overdue_suspensions

    now = clock()
    notifier = MockAlertNotifier()
    recipient = (settings.service_area_alert_recipient or "").strip()
    with database.session_factory() as session:
        escalated = escalate_overdue_suspensions(session, notifier, [recipient], now)
        session.commit()
    report: dict[str, Any] = {"command": "service-area-alert", "channel": notifier.name, "real": notifier.real,
                              "escalated_change_ids": escalated, "run_id": run_id_var.get()}
    return (EXIT_OK if len(notifier.sent) == len(escalated) else EXIT_PROBLEMS), report


def _amc_visit_create(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """CUS-SUB-001 (contract 16.1): each AMC visit becomes a normal scheduled Instant job AMC_VISIT_CREATE_DAYS_AHEAD
    (7) days before it (pay per visit; an unpaid visit is cancelled by `payment_expiry`, never charged)."""
    from app.alerts.escalation import EXIT_OK, EXIT_PROBLEMS
    from app.amc.service import context_from_settings, run_visits
    from app.payments.provider import build_payment_provider

    service_area = None
    if settings.service_area_enforcement_enabled:
        from app.service_area.config import load_service_area

        service_area = load_service_area(settings.service_area_config_path,
                                         production=settings.app_env == "production")
    ctx = context_from_settings(settings, build_payment_provider(settings), service_area)
    result = run_visits(database, clock(), ctx)
    report: dict[str, Any] = {"command": "amc-visit-create", "run_id": run_id_var.get(), **result}
    return (EXIT_PROBLEMS if result["failed"] else EXIT_OK), report


def _agency_access_reminders(database: Any, settings: Any,
                             clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """Contract 17.5 E-397: agency access reminders (7 and 1 days), expiries and the missing-review alert (mock)."""
    from app.alerts.escalation import EXIT_OK
    from app.marketing.agencies import run_reminders

    return EXIT_OK, {"command": "agency-access-reminders", "run_id": run_id_var.get(), **run_reminders(database,
                                                                                                         clock())}


def _campaign_send(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """Contract 17.1 E-354: due campaigns, per recipient consent / cap / quiet hours / rate / alarm (mock sender)."""
    from app.alerts.escalation import EXIT_OK
    from app.marketing.campaigns import run_sends

    return EXIT_OK, {"command": "campaign-send", "run_id": run_id_var.get(), **run_sends(database, settings, clock())}


def _lead_retention(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """Handover v1.32 10P (D13): erase the phone of finished leads after LEAD_RETENTION_DAYS."""
    from app.alerts.escalation import EXIT_OK
    from app.marketing.d13 import run_lead_retention

    return EXIT_OK, {"command": "lead-retention", "run_id": run_id_var.get(),
                     **run_lead_retention(database, settings, clock())}


def _coupon_redemption_sync(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """Contract 17.2: coupon redemptions follow their job's payment and cancellation."""
    from app.alerts.escalation import EXIT_OK
    from app.marketing.coupons import run_sync

    return EXIT_OK, {"command": "coupon-redemption-sync", "run_id": run_id_var.get(), **run_sync(database, clock())}


def _referral_grant(database: Any, settings: Any, clock: Callable[[], datetime]) -> tuple[int, dict[str, Any]]:
    """Contract 17.3 (E-366): referrals held on the first paid completed job, granted after the hold."""
    from app.alerts.escalation import EXIT_OK
    from app.marketing.referrals import run_grants

    return EXIT_OK, {"command": "referral-grant", "run_id": run_id_var.get(), **run_grants(database, settings, clock())}


def _t2(module: str, name: str) -> TaskRun:
    """A Session T2 run function, imported when the task runs (as the other tasks import theirs)."""
    import importlib

    return getattr(importlib.import_module(module), name)


@dataclass(frozen=True)
class Task:
    name: str
    enabled: Callable[[Any], bool]
    interval: Callable[[Any], int]
    run: TaskRun


TASKS: tuple[Task, ...] = (
    Task("offer_expiry", lambda s: True, lambda s: s.scheduler_offer_expiry_interval_seconds, _offer_expiry),
    Task("auto_dispatch", lambda s: s.instant_auto_dispatch_enabled, lambda s: s.scheduler_dispatch_interval_seconds,
         _auto_dispatch),
    Task("deliver", lambda s: s.instant_notifications_enabled, lambda s: s.scheduler_deliver_interval_seconds,
         _deliver),
    Task("alert_escalation", lambda s: s.instant_alert_escalation_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _alert_escalation),
    Task("payment_expiry", lambda s: s.instant_payments_enabled, lambda s: s.scheduler_offer_expiry_interval_seconds,
         _payment_expiry),
    Task("no_partner_cancel", lambda s: s.instant_payments_enabled and s.instant_cancellation_enabled,
         lambda s: s.scheduler_offer_expiry_interval_seconds, _no_partner_cancel),
    Task("subscription_expiry", lambda s: s.subscription_billing_enabled,
         lambda s: s.scheduler_offer_expiry_interval_seconds, _subscription_expiry),  # S1-T3 (no grace)
    Task("team_invite_expiry", lambda s: s.instant_teams_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _team_invite_expiry),  # S1-T3
    Task("tolet_expiry", lambda s: s.tolet_enabled,
         lambda s: s.scheduler_offer_expiry_interval_seconds, _tolet_expiry),  # S1-T4 (expiry is server-driven)
    Task("reconciliation_daily", lambda s: s.reconciliation_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _reconciliation_daily),  # S1-T5 (idempotent per day)
    Task("kpi_snapshot", lambda s: s.kpi_reports_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _kpi_snapshot),  # S1-T5 (idempotent per day)
    Task("scheduled_release", lambda s: s.instant_scheduled_booking_enabled,
         lambda s: s.scheduler_offer_expiry_interval_seconds, _scheduled_release),  # S1-T2
    Task("service_area_alert", lambda s: bool((s.service_area_alert_recipient or "").strip()),
         lambda s: s.scheduler_escalation_interval_seconds, _service_area_alert),
    Task("amc_visit_create", lambda s: (s.customer_subscriptions_enabled and s.instant_payments_enabled
                                        and s.instant_scheduled_booking_enabled),
         lambda s: s.scheduler_escalation_interval_seconds, _amc_visit_create),  # CUS-SUB-001 (idempotent per visit)
    Task("agency_access_reminders", lambda s: s.marketing_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _agency_access_reminders),  # 17.5 (idempotent per day)
    Task("campaign_send", lambda s: s.marketing_enabled and s.marketing_campaign_send_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _campaign_send),  # 17.1 (one result per recipient)
    Task("lead_retention", lambda s: s.marketing_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _lead_retention),  # 10P D13 (idempotent)
    Task("coupon_redemption_sync", lambda s: s.marketing_enabled and s.coupons_enabled,
         lambda s: s.scheduler_escalation_interval_seconds, _coupon_redemption_sync),  # 17.2 (idempotent)
    Task("referral_grant", lambda s: s.marketing_enabled and s.coupons_enabled and s.referrals_enabled
         and s.referral_reward_minor is not None,
         lambda s: s.scheduler_escalation_interval_seconds, _referral_grant),  # 17.3 (idempotent per referral)
    # Handover 10I (I-9, CR-T2-12/16): Session T2's task-shaped runs, wired by T. Each is safe to run every minute.
    Task("payout_week_close", lambda s: s.instant_payouts_enabled, lambda s: s.scheduler_escalation_interval_seconds,
         lambda d, s, c: _t2("app.payouts.ops", "scheduler_close_weeks")(d, s, c)),
    Task("sos_escalation", lambda s: s.instant_sos_enabled, lambda s: s.scheduler_offer_expiry_interval_seconds,
         lambda d, s, c: _t2("app.sos.ops", "run_escalate")(d, s, c)),
    Task("trial_reminders", lambda s: s.instant_notifications_enabled,
         lambda s: s.scheduler_escalation_interval_seconds,
         lambda d, s, c: _t2("app.notifications.journey", "run_trial_reminders")(d, s, c)),
)
TASK_NAMES = tuple(t.name for t in TASKS)


# --- Heartbeats and backoff ------------------------------------------------------------------------------------


def next_delay(interval: int, failures: int) -> int:
    return interval if failures <= 0 else min(interval * 2 ** failures, MAX_BACKOFF_SECONDS)


def _status_of(code: int) -> TaskStatus:
    return {EXIT_OK: TaskStatus.OK, EXIT_LOCKED: TaskStatus.SKIPPED_LOCKED}.get(code, TaskStatus.PROBLEMS)


def _heartbeat(database: Any, task: str, instance_id: str, now: datetime, **values: Any) -> SchedulerHeartbeat:
    for _ in range(2):  # a concurrent first insert by another instance: retry as an update
        with database.session_factory() as s:
            row = s.get(SchedulerHeartbeat, task)
            if row is None:
                row = SchedulerHeartbeat(task=task, instance_id=instance_id, consecutive_failures=0, updated_at=now)
                s.add(row)
            row.instance_id, row.updated_at = instance_id, now
            for key, value in values.items():
                setattr(row, key, value)
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                continue
            s.refresh(row)
            s.expunge(row)
            return row
    raise RuntimeError(f"could not record the heartbeat of {task}")


class Scheduler:
    def __init__(self, database: Any, settings: Any, *, tasks: tuple[str, ...] | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC), instance_id: str | None = None,
                 registry: tuple[Task, ...] = TASKS) -> None:
        self.database, self.settings, self.clock = database, settings, clock
        self.instance_id = instance_id or f"sch-{uuid4().hex[:12]}"
        wanted = set(tasks or TASK_NAMES)
        self.tasks = [t for t in registry if t.name in wanted and t.enabled(settings)]
        self.stopping = False

    def _due_at(self, task: Task) -> datetime | None:
        with self.database.session_factory() as s:
            row = s.get(SchedulerHeartbeat, task.name)
            return row.next_run_at if row is not None else None

    def run_task(self, task: Task) -> TaskStatus:
        """Instant Cycle 6 WS3: one run id per task execution (`run-<hex>`, the
        lease-holder format), bound with the task name and this instance in
        the log context and handed to the task, so its lease, its report,
        `dispatch_attempts.run_id` and every log line share it. Timing,
        backoff, heartbeats and statuses are unchanged."""
        from app.maintenance.lock import new_holder

        run_id = new_holder()
        with log_context(run_id=run_id, task=task.name, scheduler_instance=self.instance_id):
            return self._run_task(task)

    def _run_task(self, task: Task) -> TaskStatus:
        timer = time.monotonic()
        logger.info("scheduler task %s started", task.name, extra={"fields": {"event": "scheduler_task_started"}})
        started = self.clock()
        previous = None
        with self.database.session_factory() as s:
            row = s.get(SchedulerHeartbeat, task.name)
            previous = row.consecutive_failures if row is not None else 0
        _heartbeat(self.database, task.name, self.instance_id, started, last_started_at=started)
        error_type = None
        try:
            code, _report = task.run(self.database, self.settings, self.clock)
            status = _status_of(code)
        except Exception as exc:  # noqa: BLE001 - recorded (type only), retried with backoff
            logger.exception("scheduler task %s failed", task.name)
            status, error_type = TaskStatus.ERROR, type(exc).__name__
        finished = self.clock()
        if status in (TaskStatus.PROBLEMS, TaskStatus.ERROR):
            failures = previous + 1
        elif status == TaskStatus.OK:
            failures = 0
        else:
            failures = previous  # skipped_locked: another instance is running it
        delay = next_delay(task.interval(self.settings), failures)
        _heartbeat(self.database, task.name, self.instance_id, finished, last_finished_at=finished,
                   last_status=status.value, consecutive_failures=failures, last_error_type=error_type,
                   next_run_at=finished + timedelta(seconds=delay))
        duration_ms = round((time.monotonic() - timer) * 1000, 1)
        logger.info("scheduler task %s finished: %s in %.1fms; next run in %ss", task.name, status.value,
                    duration_ms, delay,
                    extra={"fields": {"event": "scheduler_task_finished", "status": status.value,
                                      "duration_ms": duration_ms, "consecutive_failures": failures,
                                      "next_run_in_seconds": delay, "error_type": error_type}})
        return status

    def tick(self) -> dict[str, str]:
        """Run every enabled task that is due now (in order). Returns task → status."""
        ran: dict[str, str] = {}
        for task in self.tasks:
            if self.stopping:
                break
            due_at = self._due_at(task)
            now = self.clock()
            if due_at is not None and (due_at if due_at.tzinfo else due_at.replace(tzinfo=UTC)) > now:
                continue
            ran[task.name] = self.run_task(task).value
        return ran

    def run_forever(self, sleep: Callable[[float], None] = time.sleep, poll_seconds: float = 1.0) -> None:
        """Loop until stopped. A tick that raises (e.g. the database is unreachable,
        so not even a heartbeat can be written) never kills the process: it is
        logged (type only) and retried after a capped, doubling pause."""
        outage = 0
        while not self.stopping:
            try:
                self.tick()
                outage, pause = 0, 5.0
            except Exception as exc:  # noqa: BLE001 - survive an outage; leases keep restarts safe
                outage += 1
                pause = float(next_delay(5, outage))
                with log_context(scheduler_instance=self.instance_id):
                    logger.error("scheduler tick failed (%s); retrying in %ss", type(exc).__name__, int(pause))
            waited = 0.0
            while not self.stopping and waited < pause:
                sleep(poll_seconds)
                waited += poll_seconds

    def stop(self, *_: Any) -> None:
        self.stopping = True


# --- Monitoring (contract §4) ----------------------------------------------------------------------------------


def stale_after(interval: int) -> timedelta:
    return timedelta(seconds=3 * interval + 60)


def status(db: Any, settings: Any, now: datetime) -> list[dict[str, Any]]:
    rows = {r.task: r for r in db.scalars(select(SchedulerHeartbeat))}
    out = []
    for task in TASKS:
        row = rows.get(task.name)
        interval = task.interval(settings)
        finished = row.last_finished_at if row is not None else None
        if finished is not None and finished.tzinfo is None:
            finished = finished.replace(tzinfo=UTC)
        enabled = bool(settings.instant_scheduler_enabled and task.enabled(settings))
        out.append({
            "task": task.name, "enabled": enabled, "interval_seconds": interval,
            "last_started_at": row.last_started_at if row else None, "last_finished_at": finished,
            "last_status": row.last_status if row else None,
            "consecutive_failures": row.consecutive_failures if row else 0,
            "last_error_type": row.last_error_type if row else None, "next_run_at": row.next_run_at if row else None,
            "stale": enabled and (finished is None or now - finished > stale_after(interval)),
        })
    return out


# --- CLI ---------------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.scheduler", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the scheduler (until SIGINT/SIGTERM, or one pass with --once)")
    run.add_argument("--once", action="store_true", help="run every due task once and exit")
    run.add_argument("--tasks", default=",".join(TASK_NAMES), help="comma-separated subset of " + ",".join(TASK_NAMES))
    args = parser.parse_args(argv)

    # A standalone process: register every model so cross-module foreign keys resolve.
    import app.db.models  # noqa: F401
    from app.core.config import get_settings
    from app.db.session import Database

    settings = get_settings()
    if not settings.instant_scheduler_enabled:
        print("INSTANT_SCHEDULER_ENABLED is not true; nothing to do.")
        return EXIT_DISABLED
    tasks = tuple(t.strip() for t in args.tasks.split(",") if t.strip())
    unknown = [t for t in tasks if t not in TASK_NAMES]
    if unknown:
        parser.error(f"unknown task(s): {', '.join(unknown)}")
    from app.core.logging import configure_logging

    configure_logging(settings.log_level, settings.log_format, service="scheduler", environment=settings.app_env,
                      deployment=settings.deployment_env)
    database = Database(settings.database_url)
    scheduler = Scheduler(database, settings, tasks=tasks)
    try:
        if args.once:
            ran = scheduler.tick()
            print(", ".join(f"{k}={v}" for k, v in ran.items()) or "no task due")
            return EXIT_PROBLEMS if any(v in ("problems", "error") for v in ran.values()) else EXIT_OK
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, scheduler.stop)
        print(f"scheduler {scheduler.instance_id}: tasks {', '.join(t.name for t in scheduler.tasks)}", flush=True)
        scheduler.run_forever()
        return EXIT_OK
    finally:
        database.dispose()


if __name__ == "__main__":
    sys.exit(main())
