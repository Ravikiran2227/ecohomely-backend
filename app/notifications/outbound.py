"""T2-M1: the one producer entry point for contract section 5 messages, with the consent rule (COM-CNS-001).

    send(db, recipient_type=..., recipient_id=..., category=..., title=..., body=..., now=..., channel=..., phone_e164=...)

Transactional categories (booking, payment, partner assigned, arrival, codes, refunds, SOS, account and onboarding
status, tickets; contract section 4) are queued as before. **Non-transactional** categories (`CONSENT_PURPOSE`
below) are queued only with a current opt-in for that recipient, channel and purpose in the consent ledger; without
one, or if the check fails for any reason, the row is written as `suppressed` and is never delivered (fail closed).
Delivery checks the consent again (`app.notifications.delivery`), so a withdrawal before delivery still wins.

The outbox row stays in the caller's transaction (written with the change that causes it). For SMS only the last
4 digits of the number are stored. Texts stay generic (no address, phone, name, OTP or amount)."""

import re
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from app.consent.models import ConsentPurpose, SubjectType
from app.consent.service import is_allowed
from app.notifications.models import Channel, DeliveryStatus, Notification, NotificationCategory, RecipientType

C = NotificationCategory

# Categories that need consent, and the purpose they need (decision T2-2; configurable here, conservative).
CONSENT_PURPOSE: dict[NotificationCategory, ConsentPurpose] = {
    C.AREA_OPENED: ConsentPurpose.SERVICE_AVAILABILITY,
    C.RATING_REQUEST: ConsentPurpose.SERVICE_FEEDBACK,
    C.SOS_EMERGENCY_CONTACT: ConsentPurpose.EMERGENCY_CONTACT,
}
E164 = re.compile(r"^\+[1-9]\d{7,14}$")


def consent_subject(recipient_type: str, recipient_id: str) -> tuple[SubjectType, str] | None:
    """Whose consent decides: the customer for customer and contact rows, the worker for worker rows."""
    if recipient_type in (RecipientType.CUSTOMER.value, RecipientType.CONTACT.value):
        return SubjectType.CUSTOMER, recipient_id
    if recipient_type == RecipientType.WORKER.value:
        return SubjectType.WORKER, recipient_id
    return None  # staff: no consent ledger; staff never get non-transactional categories


def consent_allows(db: Session, recipient_type: str, recipient_id: str, category: str, channel: str) -> bool:
    """True for a transactional category; for the others only a current opt-in. Fail closed."""
    try:
        purpose = CONSENT_PURPOSE.get(NotificationCategory(category))
    except ValueError:
        return False
    if purpose is None:
        return True
    subject = consent_subject(recipient_type, recipient_id)
    if subject is None:
        return False
    return is_allowed(db, subject[0], subject[1], channel, purpose.value)


def send(db: Session, *, recipient_type: RecipientType, recipient_id: str, category: NotificationCategory, title: str,
         body: str, now: datetime, channel: Channel = Channel.PUSH, phone_e164: str | None = None,
         job_id: str | None = None, offer_id: str | None = None, data: dict[str, Any] | None = None) -> Notification:
    if channel == Channel.SMS:
        if phone_e164 is None or not E164.fullmatch(phone_e164):
            raise ValueError("An SMS needs the recipient's E.164 number (only its last 4 digits are stored).")
    elif recipient_type in (RecipientType.STAFF, RecipientType.CONTACT):
        raise ValueError("Staff and emergency contacts are reached by SMS only.")
    allowed = consent_allows(db, recipient_type.value, recipient_id, category.value, channel.value)
    row = Notification(
        id=f"ntf-{uuid4().hex}", recipient_type=recipient_type.value, recipient_id=recipient_id,
        category=category.value, title=title[:120], body=body[:500], job_id=job_id, offer_id=offer_id, data=data,
        channel=channel.value, recipient_last4=phone_e164[-4:] if channel == Channel.SMS and phone_e164 else None,
        delivery_status=(DeliveryStatus.PENDING if allowed else DeliveryStatus.SUPPRESSED).value,
        last_error=None if allowed else "consent_missing", delivery_attempts=0, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    return row
