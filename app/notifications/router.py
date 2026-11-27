"""Instant Cycle 3: device-token and notification-feed routes
(INSTANT_NOTIFICATIONS_ENABLED; absent — 404 — while off).

    PUT    /customer/devices · DELETE /customer/devices/{id}
    GET    /customer/notifications · POST /customer/notifications/{id}/read
    PUT    /worker/devices   · DELETE /worker/devices/{id}
    GET    /worker/notifications   · POST /worker/notifications/{id}/read

The token is never returned. The feed's `delivery` says what happened to the
push: `simulated` means NOTHING was sent (mock provider)."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, field_serializer

from app.auth.dependencies import CurrentWorker
from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.identity import CurrentCustomer
from app.notifications import service
from app.notifications.models import (
    DeliveryStatus, DeviceToken, Notification, NotificationCategory, OwnerType, Platform,
)
from app.workers.dependencies import CurrentWorkerRecord, DbSession

Token = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class _Times(BaseModel):
    @field_serializer("*", when_used="always", check_fields=False)
    def _as_utc(self, value: Any) -> Any:
        return _utc(value) if isinstance(value, datetime) else value


class DeviceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: Token
    platform: Platform


class DeviceResponse(_Times):
    id: str
    platform: Platform
    active: bool
    registered_at: datetime
    last_seen_at: datetime

    @classmethod
    def of(cls, d: DeviceToken) -> "DeviceResponse":
        return cls(id=d.id, platform=Platform(d.platform), active=d.active, registered_at=d.created_at,
                   last_seen_at=d.last_seen_at)


class NotificationResponse(_Times):
    id: str
    category: str
    title: str
    body: str
    job_id: str | None
    offer_id: str | None
    created_at: datetime
    read_at: datetime | None
    delivery: str

    @classmethod
    def of(cls, n: Notification) -> "NotificationResponse":
        return cls(id=n.id, category=n.category, title=n.title, body=n.body, job_id=n.job_id, offer_id=n.offer_id,
                   created_at=n.created_at, read_at=n.read_at, delivery=n.delivery_status)


class NotificationPage(BaseModel):
    items: list[NotificationResponse]
    unread: int
    limit: int
    offset: int
    total: int
    has_more: bool


def _page(rows: list[Notification], total: int, unread: int, limit: int, offset: int) -> NotificationPage:
    return NotificationPage(items=[NotificationResponse.of(r) for r in rows], unread=unread, limit=limit, offset=offset,
                            total=total, has_more=offset + len(rows) < total)


customer_router = APIRouter(prefix="/customer", tags=["customer"])
worker_router = APIRouter(prefix="/worker", tags=["notifications"])


@customer_router.put("/devices", response_model=DeviceResponse)
def customer_register(body: DeviceRegistration, customer: CurrentCustomer, db: DbSession, now: Now) -> DeviceResponse:
    return DeviceResponse.of(service.register_device(db, OwnerType.CUSTOMER, customer.id, body.token, body.platform,
                                                     now))


@customer_router.delete("/devices/{device_id}", status_code=204)
def customer_unregister(device_id: str, customer: CurrentCustomer, db: DbSession, now: Now) -> Response:
    service.unregister_device(db, OwnerType.CUSTOMER, customer.id, device_id, now)
    return Response(status_code=204)


@customer_router.get("/notifications", response_model=NotificationPage)
def customer_feed(customer: CurrentCustomer, db: DbSession, limit: Limit = 20, offset: Offset = 0) -> NotificationPage:
    rows, total, unread = service.feed(db, OwnerType.CUSTOMER, customer.id, limit, offset)
    return _page(rows, total, unread, limit, offset)


@customer_router.post("/notifications/{notification_id}/read", response_model=NotificationResponse)
def customer_read(notification_id: str, customer: CurrentCustomer, db: DbSession, now: Now) -> NotificationResponse:
    return NotificationResponse.of(service.mark_read(db, OwnerType.CUSTOMER, customer.id, notification_id, now))


@worker_router.put("/devices", response_model=DeviceResponse)
def worker_register(body: DeviceRegistration, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                    now: Now) -> DeviceResponse:
    return DeviceResponse.of(service.register_device(db, OwnerType.WORKER, identity.worker_id, body.token,
                                                     body.platform, now))


@worker_router.delete("/devices/{device_id}", status_code=204)
def worker_unregister(device_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                      now: Now) -> Response:
    service.unregister_device(db, OwnerType.WORKER, identity.worker_id, device_id, now)
    return Response(status_code=204)


@worker_router.get("/notifications", response_model=NotificationPage)
def worker_feed(identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession, limit: Limit = 20,
                offset: Offset = 0) -> NotificationPage:
    rows, total, unread = service.feed(db, OwnerType.WORKER, identity.worker_id, limit, offset)
    return _page(rows, total, unread, limit, offset)


@worker_router.post("/notifications/{notification_id}/read", response_model=NotificationResponse)
def worker_read(notification_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                now: Now) -> NotificationResponse:
    return NotificationResponse.of(service.mark_read(db, OwnerType.WORKER, identity.worker_id, notification_id, now))


# --- Cycle 4: Ops delivery tracking (contract §2.5). Never a token. ---------------------------------------------


class OpsNotification(_Times):
    id: str
    recipient_type: str
    recipient_id: str
    category: str
    title: str
    job_id: str | None
    offer_id: str | None
    route: str | None
    delivery_status: str
    delivery_attempts: int
    next_attempt_at: datetime | None
    last_error: str | None
    created_at: datetime
    delivered_at: datetime | None
    read_at: datetime | None

    @classmethod
    def of(cls, n: Notification) -> "OpsNotification":
        return cls(id=n.id, recipient_type=n.recipient_type, recipient_id=n.recipient_id, category=n.category,
                   title=n.title, job_id=n.job_id, offer_id=n.offer_id, route=service.route_for(n),
                   delivery_status=n.delivery_status, delivery_attempts=n.delivery_attempts,
                   next_attempt_at=n.next_attempt_at, last_error=n.last_error, created_at=n.created_at,
                   delivered_at=n.delivered_at, read_at=n.read_at)


class OpsDelivery(_Times):
    attempt: int
    device_id: str
    platform: str
    outcome: str
    error_code: str | None
    created_at: datetime


class OpsNotificationDetail(OpsNotification):
    deliveries: list[OpsDelivery]


class OpsNotificationPage(BaseModel):
    items: list[OpsNotification]
    total: int
    limit: int
    offset: int
    has_more: bool


dev_operations_router = APIRouter(prefix="/dev/operations/notifications", tags=["dev operations"])


@dev_operations_router.get("", response_model=OpsNotificationPage)
def ops_notifications(_: OperationsActor, db: DbSession, status: DeliveryStatus | None = None,
                      recipient_type: OwnerType | None = None, category: NotificationCategory | None = None,
                      limit: Limit = 50, offset: Offset = 0) -> OpsNotificationPage:
    rows, total = service.ops_page(db, status=status and status.value,
                                   recipient_type=recipient_type and recipient_type.value,
                                   category=category and category.value, limit=limit, offset=offset)
    return OpsNotificationPage(items=[OpsNotification.of(r) for r in rows], total=total, limit=limit, offset=offset,
                               has_more=offset + len(rows) < total)


@dev_operations_router.get("/{notification_id}", response_model=OpsNotificationDetail)
def ops_notification(notification_id: str, _: OperationsActor, db: DbSession) -> OpsNotificationDetail:
    row = db.get(Notification, notification_id)
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Notification not found.")
    base = OpsNotification.of(row).model_dump()
    return OpsNotificationDetail(**base, deliveries=[
        OpsDelivery(attempt=d.attempt, device_id=d.device_id, platform=platform, outcome=d.outcome,
                    error_code=d.error_code, created_at=d.created_at) for d, platform in service.deliveries_of(db, row.id)])
