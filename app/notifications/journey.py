"""T2-M6: notification triggers for the journey events that had none (contract section 5). NEW / RECONSTRUCTED.

Session T's Cycle 3 producer (`app.notifications.service.on_job_event`) already writes the customer `booking_update`
messages (payment captured, accepted, on the way, arrived, started, completed, no-show) and the offer and cancel
messages; their categories are pinned by the recorded contract fixtures, so they are NOT changed here (decision
T2-39). This module adds, in the SAME transaction as the change (mapper listeners, no Session T file changes):

    job event `assigned` (E-93, direct assignment)        -> partner  `offer_new` (accept or decline in the app)
    job event `dispatch_reopened` after a partner left     -> customer `partner_changed`
    job event `quality_passed` (completed)                 -> customer `rating_request`   (needs consent: feedback)
    payment of kind `balance` created                      -> customer `balance_due`
    refund `processed`                                     -> customer `refund_processed`
    gate decision 3 / 5 / 6 (passed or failed)             -> partner  `kyc_decision` / `assessment_result` /
                                                                      `instant_activated` (6 passed only)
    trial ends within TRIAL_ENDING_NOTICE_HOURS / ended    -> partner  `trial_ending` / `trial_expired`
                                                              (`python -m app.notifications.journey trial-reminders`)

Only while INSTANT_NOTIFICATIONS_ENABLED (the session flag Session T's producer uses). Delivery stays with the mock
providers. The consent rule of T2-M1 applies (`outbound.consent_allows`): without an opt-in a non-transactional row
is written `suppressed` and never delivered. Texts are generic: no name, phone, address, OTP or amount."""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import event, insert, inspect, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, object_session

from app.gates.models import WorkerGateDecision, WorkerSubscription
from app.jobs.events import JobEvent
from app.jobs.models import Job
from app.notifications.models import DeliveryStatus, Notification, NotificationCategory, RecipientType
from app.notifications.outbound import consent_allows
from app.notifications.service import NOTIFICATIONS_SESSION_FLAG
from app.payments.models import Payment, PaymentKind, Refund, RefundStatus
from app.workers.models import Worker

C = NotificationCategory
_jobs, _workers, _payments = Job.__table__, Worker.__table__, Payment.__table__
GATE_MESSAGES: dict[int, tuple[NotificationCategory, str]] = {
    3: (C.KYC_DECISION, "Your documents were reviewed. Open the app to see the result."),
    5: (C.ASSESSMENT_RESULT, "Your assessment result is ready. Open the app to see it."),
    6: (C.INSTANT_ACTIVATED, "You are now active for Instant jobs."),
}


def _enabled(target: Any) -> bool:
    session = object_session(target)
    return bool(session is not None and session.info.get(NOTIFICATIONS_SESSION_FLAG))


def queue(connection: Connection, *, recipient_type: RecipientType, recipient_id: str, category: NotificationCategory,
          title: str, body: str, now: datetime, job_id: str | None = None, data: dict[str, Any] | None = None) -> bool:
    """One push outbox row on the flushing connection; `suppressed` without the consent a category needs."""
    with Session(bind=connection) as reader:
        allowed = consent_allows(reader, recipient_type.value, recipient_id, category.value, "push")
    connection.execute(insert(Notification.__table__).values(
        id=f"ntf-{uuid4().hex}", recipient_type=recipient_type.value, recipient_id=recipient_id,
        category=category.value, title=title[:120], body=body[:500], job_id=job_id, offer_id=None, data=data,
        channel="push", recipient_last4=None,
        delivery_status=(DeliveryStatus.PENDING if allowed else DeliveryStatus.SUPPRESSED).value,
        last_error=None if allowed else "consent_missing", delivery_attempts=0, created_at=now, updated_at=now))
    return allowed


def _job(connection: Connection, job_id: str) -> Any:
    return connection.execute(select(_jobs.c.customer_id, _jobs.c.assigned_worker_id, _jobs.c.service_category)
                              .where(_jobs.c.id == job_id)).one_or_none()


def _worker_for_subject(connection: Connection, subject: str) -> str | None:
    return connection.execute(select(_workers.c.id).where(_workers.c.auth_subject == subject)).scalar()


def _now(target: Any, attribute: str) -> datetime:
    """The row's own time if it is already loaded (no reload inside the flush), else the wall clock."""
    value = inspect(target).dict.get(attribute)
    return value if isinstance(value, datetime) else datetime.now(UTC)


def _on_job_event(_mapper: Any, connection: Connection, target: JobEvent) -> None:
    if not _enabled(target) or target.event_type not in ("assigned", "dispatch_reopened", "quality_passed"):
        return
    job, now, details = _job(connection, target.job_id), _now(target, "created_at"), target.details or {}
    if job is None:
        return
    service = job.service_category
    if target.event_type == "assigned" and job.assigned_worker_id:
        queue(connection, recipient_type=RecipientType.WORKER, recipient_id=job.assigned_worker_id,
              category=C.OFFER_NEW, title="Job assigned to you",
              body=f"A {service} job was assigned to you. Accept or decline it in the app.", now=now,
              job_id=target.job_id, data={"assigned": True})
    elif target.event_type == "dispatch_reopened" and details.get("unassigned_worker_id") and job.customer_id:
        queue(connection, recipient_type=RecipientType.CUSTOMER, recipient_id=job.customer_id,
              category=C.PARTNER_CHANGED, title="Finding another professional",
              body=f"We are finding another professional for your {service} booking.", now=now, job_id=target.job_id)
    elif target.event_type == "quality_passed" and job.customer_id:
        queue(connection, recipient_type=RecipientType.CUSTOMER, recipient_id=job.customer_id,
              category=C.RATING_REQUEST, title="How did it go?",
              body=f"Please rate your {service} service.", now=now, job_id=target.job_id)


def _on_payment(_mapper: Any, connection: Connection, target: Payment) -> None:
    if not _enabled(target) or target.kind != PaymentKind.BALANCE.value:
        return
    job = _job(connection, target.job_id)
    if job is not None and job.customer_id:
        queue(connection, recipient_type=RecipientType.CUSTOMER, recipient_id=job.customer_id, category=C.BALANCE_DUE,
              title="Balance due", body=f"The balance for your {job.service_category} booking is due in the app.",
              now=_now(target, "created_at"), job_id=target.job_id)


def _on_refund(_mapper: Any, connection: Connection, target: Refund) -> None:
    if not _enabled(target) or target.status != RefundStatus.PROCESSED.value:
        return
    if RefundStatus.PROCESSED.value not in (inspect(target).attrs.status.history.added or ()):
        return  # the status did not become `processed` in this flush (another column changed)
    row =connection.execute(select(_payments.c.job_id).where(_payments.c.id == target.payment_id)).one_or_none()
    job = None if row is None else _job(connection, row.job_id)
    if job is not None and job.customer_id:
        queue(connection, recipient_type=RecipientType.CUSTOMER, recipient_id=job.customer_id,
              category=C.REFUND_PROCESSED, title="Refund processed",
              body=f"Your refund for the {job.service_category} booking was processed.",
              now=_now(target, "updated_at"), job_id=row.job_id)


def _on_gate_decision(_mapper: Any, connection: Connection, target: WorkerGateDecision) -> None:
    if not _enabled(target) or target.gate not in GATE_MESSAGES:
        return
    if target.gate == 6 and target.outcome != "passed":
        return
    category, body = GATE_MESSAGES[target.gate]
    recipient = _worker_for_subject(connection, target.auth_subject) or target.auth_subject  # OPEN-T2-12
    queue(connection, recipient_type=RecipientType.WORKER, recipient_id=recipient, category=category,
          title="Onboarding update", body=body, now=_now(target, "decided_at"), data={"gate": target.gate})


# --- trial reminders (scheduler) ----------------------------------------------------------------------------------------

def _sent(db: Session, recipient: str, category: NotificationCategory, ends: str) -> bool:
    """REVIEW_S1 H9: matched in SQL (JSON field, one row at most), not by loading the recipient's whole category."""
    return db.scalar(select(Notification.id).where(
        Notification.recipient_id == recipient, Notification.category == category.value,
        Notification.data["trial_ends_at"].as_string() == ends).limit(1)) is not None


def trial_reminders(db: Session, *, now: datetime, notice_hours: int) -> list[dict[str, str]]:
    """`trial_ending` once when a trial ends within `notice_hours`, `trial_expired` once after it ended."""
    sent: list[dict[str, str]] = []
    trials = db.scalars(select(WorkerSubscription).where(WorkerSubscription.status == "trial",
                                                         WorkerSubscription.trial_ends_at.is_not(None))).all()
    for sub in trials:
        ends = sub.trial_ends_at.replace(tzinfo=sub.trial_ends_at.tzinfo or UTC)  # type: ignore[union-attr]
        if now >= ends:
            category, title, body = C.TRIAL_EXPIRED, "Trial ended", "Your free trial has ended. New offers are paused."
        elif ends - now <= timedelta(hours=notice_hours):
            category, title, body = C.TRIAL_ENDING, "Trial ending soon", "Your free trial ends soon."
        else:
            continue
        recipient = sub.worker_id or db.scalar(select(Worker.id).where(Worker.auth_subject == sub.auth_subject)) \
            or sub.auth_subject
        stamp = ends.astimezone(UTC).isoformat()
        if _sent(db, recipient, category, stamp):
            continue
        queue(db.connection(), recipient_type=RecipientType.WORKER, recipient_id=recipient, category=category,
              title=title, body=body, now=now, data={"trial_ends_at": stamp})
        sent.append({"recipient": recipient, "category": category.value})
    return sent


def run_trial_reminders(database: Any, settings: Any, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
                        ) -> tuple[int, dict[str, Any]]:
    """A scheduler task (`app.scheduler.runner.Task` shape, CR-T2-16): queue the due trial reminders."""
    now = clock()
    with database.session_factory() as session:
        session.info[NOTIFICATIONS_SESSION_FLAG] = True
        sent = trial_reminders(session, now=now, notice_hours=settings.trial_ending_notice_hours)
        session.commit()
    return 0, {"command": "trial-reminders", "at": now.isoformat(), "queued": sent}


def main(argv: Sequence[str] | None = None, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.notifications.journey",
                                     description="trial-reminders: queue trial_ending / trial_expired (exit 3 while "
                                                 "INSTANT_NOTIFICATIONS_ENABLED is not true)")
    parser.add_argument("command", choices=["trial-reminders"])
    parser.parse_args(argv)

    import app.db.models  # noqa: F401
    from app.core.config import get_settings
    from app.db.session import Database

    settings = get_settings()
    if not settings.instant_notifications_enabled:
        print("INSTANT_NOTIFICATIONS_ENABLED is not true; nothing to do.")
        return 3
    database = Database(settings.database_url)
    try:
        code, report = run_trial_reminders(database, settings, clock)
    finally:
        database.dispose()
    print(json.dumps(report, indent=2))
    return code


for _model, _kind, _listener in ((JobEvent, "after_insert", _on_job_event), (Payment, "after_insert", _on_payment),
                                 (Refund, "after_insert", _on_refund), (Refund, "after_update", _on_refund),
                                 (WorkerGateDecision, "after_insert", _on_gate_decision)):
    if not event.contains(_model, _kind, _listener):
        event.listen(_model, _kind, _listener)


if __name__ == "__main__":
    sys.exit(main())
