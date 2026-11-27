"""Instant Cycle 3: device tokens, the notification outbox and the in-app feeds.

Producers write outbox rows in the SAME transaction as the change that causes
them (`on_job_event` is called by `app/jobs/events.record_job_event`, the
single choke point of every job status event, when the request session is
marked `NOTIFICATIONS_SESSION_FLAG`). A rolled-back change never notifies.

Texts are generic: the service name and what happened. Never an address,
phone number, customer name, OTP or amount."""

import hashlib
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.notifications.models import (
    DeliveryStatus, DeviceToken, Notification, NotificationCategory, OwnerType, Platform,
)

# `Session.info` key set by `get_db` (and the CLIs) from INSTANT_NOTIFICATIONS_ENABLED.
NOTIFICATIONS_SESSION_FLAG = "instant_notifications_enabled"

# Customer-facing booking updates by job event type (value strings, so this
# module does not import the jobs package at import time).
_CUSTOMER_UPDATES: dict[str, tuple[str, str]] = {
    "payment_captured": ("Payment received", "We received your payment for {service}."),
    "accepted": ("Professional confirmed", "A professional has been confirmed for your {service} booking."),
    "journey_started": ("Professional on the way", "Your {service} professional is on the way."),
    "arrived": ("Professional arrived", "Your {service} professional has arrived."),
    "started": ("Service started", "Your {service} service has started."),
    "evidence_submitted": ("Service completed", "Your {service} service is complete. Please review and confirm."),
    "quality_passed": ("Booking completed", "Your {service} booking is complete. Thank you!"),
    "no_show": ("Visit missed", "Your {service} visit was marked as missed. Contact support if this is wrong."),
}


def notifications_enabled(db: Session) -> bool:
    return bool(db.info.get(NOTIFICATIONS_SESSION_FLAG))


def enqueue(db: Session, *, recipient_type: OwnerType, recipient_id: str, category: NotificationCategory,
            title: str, body: str, now: datetime, job_id: str | None = None, offer_id: str | None = None,
            data: dict[str, Any] | None = None) -> Notification:
    row = Notification(
        id=f"ntf-{uuid4().hex}", recipient_type=recipient_type.value, recipient_id=recipient_id,
        category=category.value, title=title[:120], body=body[:500], job_id=job_id, offer_id=offer_id, data=data,
        delivery_status=DeliveryStatus.PENDING.value, delivery_attempts=0, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    return row


def on_job_event(db: Session, *, job_id: str, event_type: str, metadata: dict[str, Any] | None,
                 now: datetime) -> None:
    """Outbox rows for one job event (see the contract §3 table)."""
    from app.jobs.models import Job  # local: jobs.events imports this lazily

    job = db.get(Job, job_id)
    if job is None:
        return
    service = job.service_category
    details = metadata or {}
    if event_type == "offered" and details.get("worker_id"):
        enqueue(db, recipient_type=OwnerType.WORKER, recipient_id=details["worker_id"],
                category=NotificationCategory.OFFER_NEW, title="New job offer",
                body=f"New {service} job offer. Respond before it expires.", now=now, job_id=job.id,
                offer_id=details.get("offer_id"))
    elif event_type == "dispatch_reopened" and details.get("reason") == "offer_expired" and details.get("worker_id"):
        enqueue(db, recipient_type=OwnerType.WORKER, recipient_id=details["worker_id"],
                category=NotificationCategory.OFFER_EXPIRED, title="Offer expired",
                body=f"Your {service} job offer expired.", now=now, job_id=job.id, offer_id=details.get("offer_id"))
    elif event_type == "cancelled":
        if job.customer_id:
            enqueue(db, recipient_type=OwnerType.CUSTOMER, recipient_id=job.customer_id,
                    category=NotificationCategory.BOOKING_CANCELLED, title="Booking cancelled",
                    body=f"Your {service} booking was cancelled.", now=now, job_id=job.id)
        if job.assigned_worker_id:
            enqueue(db, recipient_type=OwnerType.WORKER, recipient_id=job.assigned_worker_id,
                    category=NotificationCategory.JOB_CANCELLED, title="Job cancelled",
                    body=f"A {service} job was cancelled.", now=now, job_id=job.id)
    elif event_type in _CUSTOMER_UPDATES and job.customer_id:
        title, body = _CUSTOMER_UPDATES[event_type]
        enqueue(db, recipient_type=OwnerType.CUSTOMER, recipient_id=job.customer_id,
                category=NotificationCategory.BOOKING_UPDATE, title=title, body=body.format(service=service),
                now=now, job_id=job.id, data={"event": event_type})


# --- Devices ---------------------------------------------------------------------------------------------------


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_device(db: Session, owner_type: OwnerType, owner_id: str, token: str, platform: Platform,
                    now: datetime) -> DeviceToken:
    """Upsert on the token: a token registered by someone else moves to the
    caller (one signed-in user per phone app install)."""
    digest = token_hash(token)
    device = db.scalar(select(DeviceToken).where(DeviceToken.token_hash == digest).with_for_update())
    if device is None:
        device = DeviceToken(id=f"dev-{uuid4().hex}", owner_type=owner_type.value, owner_id=owner_id,
                             platform=platform.value, token=token, token_hash=digest, active=True, last_seen_at=now,
                             created_at=now, updated_at=now)
        db.add(device)
    else:
        device.owner_type, device.owner_id, device.platform = owner_type.value, owner_id, platform.value
        device.active, device.last_seen_at, device.updated_at = True, now, now
    db.flush()
    return device


def unregister_device(db: Session, owner_type: OwnerType, owner_id: str, device_id: str, now: datetime) -> None:
    device = db.get(DeviceToken, device_id)
    if device is None or device.owner_type != owner_type.value or device.owner_id != owner_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Device not found.")
    device.active, device.updated_at = False, now
    db.flush()


def active_devices(db: Session, owner_type: str, owner_id: str) -> list[DeviceToken]:
    return list(db.scalars(select(DeviceToken).where(
        DeviceToken.owner_type == owner_type, DeviceToken.owner_id == owner_id, DeviceToken.active.is_(True))))


# --- Feeds -----------------------------------------------------------------------------------------------------


def feed(db: Session, owner_type: OwnerType, owner_id: str, limit: int, offset: int) -> tuple[list[Notification], int, int]:
    # T2-M1: a message suppressed for lack of consent is not shown in the in-app feed either.
    mine = (Notification.recipient_type == owner_type.value, Notification.recipient_id == owner_id,
            Notification.delivery_status != DeliveryStatus.SUPPRESSED.value)
    total = db.scalar(select(func.count()).select_from(Notification).where(*mine)) or 0
    unread = db.scalar(select(func.count()).select_from(Notification).where(*mine, Notification.read_at.is_(None))) or 0
    rows = list(db.scalars(select(Notification).where(*mine)
                           .order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).offset(offset)))
    return rows, total, unread


def route_for(row: Notification) -> str | None:
    """Cycle 4 deep link (contract §2.1): an app-internal path, never a URL.
    Derivable by the apps from the feed's category / job_id / offer_id too."""
    if row.recipient_type == OwnerType.CUSTOMER.value:
        return f"/bookings/{row.job_id}" if row.job_id else None
    if row.category == NotificationCategory.OFFER_NEW.value:
        return f"/offers/{row.offer_id}" if row.offer_id else "/offers"
    if row.category == NotificationCategory.OFFER_EXPIRED.value:
        return "/offers"
    return f"/jobs/{row.job_id}" if row.job_id else None


def ops_page(db: Session, *, status: str | None, recipient_type: str | None, category: str | None, limit: int,
             offset: int) -> tuple[list[Notification], int]:
    """Cycle 4 Ops delivery view: newest first."""
    filters: list[Any] = []
    if status:
        filters.append(Notification.delivery_status == status)
    if recipient_type:
        filters.append(Notification.recipient_type == recipient_type)
    if category:
        filters.append(Notification.category == category)
    total = db.scalar(select(func.count()).select_from(Notification).where(*filters)) or 0
    rows = list(db.scalars(select(Notification).where(*filters)
                           .order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).offset(offset)))
    return rows, total


def deliveries_of(db: Session, notification_id: str) -> list[tuple[Any, str]]:
    """(delivery row, device platform) per attempt, oldest first. Never the token."""
    from app.notifications.models import NotificationDelivery

    return [(d, platform) for d, platform in db.execute(
        select(NotificationDelivery, DeviceToken.platform).join(DeviceToken, DeviceToken.id == NotificationDelivery.device_id)
        .where(NotificationDelivery.notification_id == notification_id).order_by(NotificationDelivery.id)).all()]


def mark_read(db: Session, owner_type: OwnerType, owner_id: str, notification_id: str, now: datetime) -> Notification:
    row = db.get(Notification, notification_id)
    if row is None or row.recipient_type != owner_type.value or row.recipient_id != owner_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Notification not found.")
    db.execute(update(Notification).where(Notification.id == row.id, Notification.read_at.is_(None))
               .values(read_at=now).execution_options(synchronize_session=False))
    db.refresh(row)
    return row
