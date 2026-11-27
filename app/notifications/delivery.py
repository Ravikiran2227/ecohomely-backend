"""Instant Cycle 3 / 4: outbox delivery (`python -m app.notifications.ops deliver`,
or the Cycle 4 scheduler's `deliver` task).

Each due notification goes to every active device of its recipient.
- no active device → `no_device` (the in-app feed still shows it);
- mock provider → `simulated` (nothing was sent; never reported as sent);
- FCM accepted by at least one device → `sent`; every device failed →
  `failed`. A token FCM reports as unregistered/invalid is deactivated.

Cycle 4 (docs/instant_cycle4_contract.md §2):
- every device attempt is recorded in `notification_deliveries` (append-only);
- the push data carries the app-internal `route` (deep link);
- a failed notification is retried after 1, 2, 4, 8 minutes (`next_attempt_at`)
  and stays `failed` after MAX_ATTEMPTS."""

from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.notifications.models import (
    Channel, DeliveryOutcome, DeliveryStatus, Notification, NotificationDelivery,
)
from app.notifications.outbound import consent_allows
from app.notifications.provider import PushProvider
from app.notifications.service import active_devices, route_for
from app.notifications.sms import MockSmsProvider, SmsProvider

MAX_ATTEMPTS = 5


def backoff(attempt: int) -> timedelta:
    """Delay before the next try after `attempt` failed tries: 1, 2, 4, 8 minutes."""
    return timedelta(minutes=2 ** max(attempt - 1, 0))


def due(db: Session, limit: int, now: datetime | None = None) -> list[str]:
    """Pending notifications, and failed ones with attempts left whose retry
    time has come (`now` None keeps the Cycle 3 behaviour: any failed one)."""
    failed_ready = Notification.delivery_status == DeliveryStatus.FAILED.value
    if now is not None:
        failed_ready = failed_ready & or_(Notification.next_attempt_at.is_(None), Notification.next_attempt_at <= now)
    return list(db.scalars(select(Notification.id).where(
        or_(Notification.delivery_status == DeliveryStatus.PENDING.value, failed_ready),
        Notification.delivery_attempts < MAX_ATTEMPTS).order_by(Notification.created_at, Notification.id).limit(limit)))


def payload(row: Notification) -> dict[str, str]:
    data = {"category": row.category, "notification_id": row.id, **({"job_id": row.job_id} if row.job_id else {}),
            **({"offer_id": row.offer_id} if row.offer_id else {})}
    route = route_for(row)
    if route:
        data["route"] = route
    return data


def _aware(value: datetime, like: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=like.tzinfo)


def _deliver_sms(row: Notification, sms: SmsProvider | None, now: datetime) -> str:
    """T2-M1: one SMS row. No per-device delivery row (SMS has no device); the outcome is on the outbox row."""
    row.delivery_attempts += 1
    row.updated_at = now
    if sms is None:
        row.delivery_provider = None
        result_ok, error = False, "sms_provider_unavailable"
    else:
        row.delivery_provider = sms.name[:16]
        result = sms.send(row.recipient_last4, row.category, row.body)
        result_ok, error = result.ok, result.error
    if result_ok and sms is not None:
        row.delivery_status = (DeliveryStatus.SENT if sms.real else DeliveryStatus.SIMULATED).value
        row.delivered_at, row.last_error, row.next_attempt_at = now, None, None
    else:
        row.delivery_status = DeliveryStatus.FAILED.value
        row.last_error = (error or "error")[:200]
        row.next_attempt_at = now + backoff(row.delivery_attempts) if row.delivery_attempts < MAX_ATTEMPTS else None
    return row.delivery_status


def deliver_one(db: Session, notification_id: str, provider: PushProvider, now: datetime,
                sms_provider: SmsProvider | None = None) -> str:
    row = db.scalar(select(Notification).where(Notification.id == notification_id).with_for_update())
    if row is None or row.delivery_status not in (DeliveryStatus.PENDING.value, DeliveryStatus.FAILED.value):
        return "skipped"
    if (row.delivery_status == DeliveryStatus.FAILED.value and row.next_attempt_at is not None
            and _aware(row.next_attempt_at, now) > now):
        return "skipped"  # not yet due for its retry
    # T2-M1: a non-transactional message is sent only with a current consent (checked again here, fail closed).
    if not consent_allows(db, row.recipient_type, row.recipient_id, row.category, row.channel or Channel.PUSH.value):
        row.delivery_status, row.next_attempt_at = DeliveryStatus.SUPPRESSED.value, None
        row.last_error, row.updated_at = "consent_missing", now
        return DeliveryStatus.SUPPRESSED.value
    if row.channel == Channel.SMS.value:
        # T2-M1: the mock SMS provider only alongside the mock push provider (local / test); none in production yet.
        return _deliver_sms(row, sms_provider or (None if provider.real else MockSmsProvider()), now)
    devices = active_devices(db, row.recipient_type, row.recipient_id)
    row.delivery_attempts += 1
    row.delivery_provider = provider.name
    row.updated_at = now
    if not devices:
        row.delivery_status, row.next_attempt_at = DeliveryStatus.NO_DEVICE.value, None
        return DeliveryStatus.NO_DEVICE.value
    data = payload(row)
    accepted, errors = 0, []
    for device in devices:
        result = provider.send(device.token, row.title, row.body, data)
        if result.ok:
            accepted += 1
            outcome = DeliveryOutcome.SENT if provider.real else DeliveryOutcome.SIMULATED
        else:
            errors.append(result.error or "error")
            outcome = DeliveryOutcome.TOKEN_INVALID if result.token_invalid else DeliveryOutcome.FAILED
            if result.token_invalid:
                device.active, device.updated_at = False, now
        db.add(NotificationDelivery(notification_id=row.id, device_id=device.id, attempt=row.delivery_attempts,
                                    outcome=outcome.value, error_code=result.error[:64] if result.error else None,
                                    provider_message_id=result.message_id, created_at=now))
    if accepted:
        row.delivery_status = (DeliveryStatus.SENT if provider.real else DeliveryStatus.SIMULATED).value
        row.delivered_at, row.last_error, row.next_attempt_at = now, None, None
    else:
        row.delivery_status = DeliveryStatus.FAILED.value
        row.last_error = ",".join(sorted(set(errors)))[:200]
        row.next_attempt_at = now + backoff(row.delivery_attempts) if row.delivery_attempts < MAX_ATTEMPTS else None
    return row.delivery_status
