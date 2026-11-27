"""Instant Cycle 3: device tokens and the notification outbox (migration 0025)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, in_values


class OwnerType(StrEnum):
    CUSTOMER = "customer"
    WORKER = "worker"


class Platform(StrEnum):
    ANDROID = "android"
    IOS = "ios"
    WEB = "web"


class RecipientType(StrEnum):
    """T2-M1 (0030): who a notification is for. Devices exist only for customers and workers (`OwnerType`);
    staff get SMS (mock) and the console alert; `contact` is a customer's opted-in emergency contact (SMS only,
    `recipient_id` = the customer)."""

    CUSTOMER = "customer"
    WORKER = "worker"
    STAFF = "staff"
    CONTACT = "contact"


class Channel(StrEnum):
    """T2-M1 (0030): `push` (FCM or the mock, plus the in-app feed) or `sms` (mock only in the MVP)."""

    PUSH = "push"
    SMS = "sms"


class NotificationCategory(StrEnum):
    OFFER_NEW = "offer_new"
    OFFER_EXPIRED = "offer_expired"
    BOOKING_UPDATE = "booking_update"
    BOOKING_CANCELLED = "booking_cancelled"
    JOB_CANCELLED = "job_cancelled"
    EXTRA_WORK_PROPOSED = "extra_work_proposed"
    EXTRA_WORK_DECIDED = "extra_work_decided"
    # T2-M1 (0030): contract section 5 categories.
    PAYMENT_RECEIVED = "payment_received"
    BALANCE_DUE = "balance_due"
    REFUND_PROCESSED = "refund_processed"
    PARTNER_ASSIGNED = "partner_assigned"
    PARTNER_CHANGED = "partner_changed"
    PARTNER_ARRIVED = "partner_arrived"
    JOB_COMPLETED = "job_completed"
    RATING_REQUEST = "rating_request"
    KYC_DECISION = "kyc_decision"
    TRAINING_ASSIGNED = "training_assigned"
    ASSESSMENT_RESULT = "assessment_result"
    INSTANT_ACTIVATED = "instant_activated"
    TRIAL_ENDING = "trial_ending"
    TRIAL_EXPIRED = "trial_expired"
    PAYOUT_PAID = "payout_paid"
    SOS_ALERT = "sos_alert"
    STUCK_JOB = "stuck_job"
    ESCALATION = "escalation"
    SOS_EMERGENCY_CONTACT = "sos_emergency_contact"
    TICKET_REPLY = "ticket_reply"
    # A waitlisted pincode is now served (needs the `service_availability` consent).
    AREA_OPENED = "area_opened"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    # The mock provider: nothing was sent to any device. Never "sent".
    SIMULATED = "simulated"
    # Accepted by FCM (not proof of delivery to the phone).
    SENT = "sent"
    FAILED = "failed"
    NO_DEVICE = "no_device"
    # T2-M1 (0030): a non-transactional message without a current consent (or the check failed): never sent.
    SUPPRESSED = "suppressed"


class DeviceToken(Base):
    __tablename__ = "device_tokens"
    __table_args__ = (
        CheckConstraint(in_values("owner_type", [o.value for o in OwnerType]), name="owner_type_valid"),
        CheckConstraint(in_values("platform", [p.value for p in Platform]), name="platform_valid"),
        Index("ix_device_tokens_owner", "owner_type", "owner_id", "active"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_type: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    platform: Mapped[str] = mapped_column(String(8), nullable=False)
    token: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(in_values("recipient_type", [o.value for o in RecipientType]), name="recipient_type_valid"),
        CheckConstraint(in_values("category", [c.value for c in NotificationCategory]), name="category_valid"),
        CheckConstraint(in_values("delivery_status", [d.value for d in DeliveryStatus]),
                        name="delivery_status_valid"),
        CheckConstraint(in_values("channel", [c.value for c in Channel]), name="channel_valid"),
        CheckConstraint("delivery_attempts >= 0", name="delivery_attempts_non_negative"),
        Index("ix_notifications_recipient_created_at", "recipient_type", "recipient_id", "created_at"),
        Index("ix_notifications_delivery_status_created_at", "delivery_status", "created_at"),
        Index("ix_notifications_delivery_status_next_attempt_at", "delivery_status", "next_attempt_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    recipient_type: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_id: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(String(500), nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=True)
    offer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    delivery_status: Mapped[str] = mapped_column(String(16), nullable=False)
    delivery_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    delivery_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Cycle 4 (0026): when a failed notification may be retried (backoff); null = now.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # T2-M1 (0030): the channel, and for SMS only the last 4 digits of the number (the mock records these; the full
    # number is never stored on the outbox row).
    channel: Mapped[str] = mapped_column(String(8), nullable=False, default=Channel.PUSH.value,
                                         server_default=Channel.PUSH.value)
    recipient_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)


class DeliveryOutcome(StrEnum):
    SENT = "sent"
    SIMULATED = "simulated"
    FAILED = "failed"
    TOKEN_INVALID = "token_invalid"


class NotificationDelivery(Base):
    """Cycle 4 (0026): one row per device per delivery attempt. Append-only."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        CheckConstraint(in_values("outcome", [o.value for o in DeliveryOutcome]), name="outcome_valid"),
        CheckConstraint("attempt >= 1", name="attempt_positive"),
        Index("ix_notification_deliveries_notification_id_id", "notification_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    notification_id: Mapped[str] = mapped_column(String(64), ForeignKey("notifications.id", ondelete="RESTRICT"),
                                                 nullable=False)
    device_id: Mapped[str] = mapped_column(String(64), ForeignKey("device_tokens.id", ondelete="RESTRICT"),
                                           nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
