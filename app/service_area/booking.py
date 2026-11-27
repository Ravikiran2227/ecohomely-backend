"""T-M1a: what customers and staff read from the per-pincode statuses, and the booking-time check.

- `pincode_view` (E-30): status, zone, area names, `bookable` and, for a Pilot pincode, whether a slot is left today
  (`slots_available`, a boolean: the public never sees the count).
- `require_bookable` (E-32/E-42): a new Instant booking needs the pincode to be Live, or Pilot with a free slot.
  The Pilot cap counts the pincode's bookings per IST day (`jobs.service_pincode`; a booking whose advance
  payment expired does not count). The pincode row is locked for the rest of the transaction, so two
  bookings at the last slot cannot both pass.
- `join_waitlist` (E-31): interest in a pincode that is not served, with the consent given."""

import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.jobs.models import Job
from app.service_area.status import BOOKABLE
from app.service_area.status_models import (
    AreaStatus, Product, ServiceAreaPincode, ServiceAreaWaitlist,
)

IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving time
PINCODE = re.compile(r"[1-9][0-9]{5}")
PAYMENT_EXPIRED = "payment_expired"


def _fail(code: ErrorCode, message: str, reason: str, **extra: Any) -> ApiError:
    return ApiError(code, message, details={"reason": reason, **extra})


def valid_pincode(pincode: str) -> str:
    cleaned = (pincode or "").strip()
    if not PINCODE.fullmatch(cleaned):
        raise _fail(ErrorCode.VALIDATION, "The pincode must be 6 digits and not start with 0.", "pincode_invalid")
    return cleaned


def ist_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Start and end (UTC) of the IST calendar day containing `now`."""
    local = now.astimezone(IST)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


def bookings_today(db: Session, pincode: str, now: datetime) -> int:
    """The Pilot bookings that use the IST day of `now`: ASAP jobs created that day and (S1-T6, CR-A11h) scheduled
    jobs whose visit falls on that day. A scheduled job never counts on the day it was booked."""
    start, end = ist_day_bounds(now)
    expired = (Job.status == "cancelled") & (Job.cancellation_reason == PAYMENT_EXPIRED)
    scheduled = func.coalesce(Job.booking_timing, "asap") == "scheduled"  # NULL (older rows) = ASAP
    on_day = ((~scheduled & (Job.created_at >= start) & (Job.created_at < end))
              | (scheduled & (Job.scheduled_at >= start) & (Job.scheduled_at < end)))
    return db.scalar(select(func.count()).select_from(Job).where(Job.service_pincode == pincode, on_day,
                                                                 ~expired)) or 0


def pilot_cap(row: ServiceAreaPincode, default_cap: int) -> int:
    return row.pilot_daily_cap or default_cap


def pilot_slots_left(db: Session, row: ServiceAreaPincode, now: datetime, default_cap: int) -> int:
    return max(0, pilot_cap(row, default_cap) - bookings_today(db, row.pincode, now))


def _status(row: ServiceAreaPincode, product: Product) -> AreaStatus:
    return AreaStatus(row.instant_status if product is Product.INSTANT else row.regular_status)


def pincode_view(db: Session, pincode: str, product: Product, now: datetime, default_cap: int) -> dict[str, Any]:
    pincode = valid_pincode(pincode)
    row = db.get(ServiceAreaPincode, pincode)
    if row is None:
        return {"pincode": pincode, "model": product.value, "status": AreaStatus.NOT_SERVED.value, "zone": None,
                "area_names": [], "bookable": False, "slots_available": None}
    status = _status(row, product)
    left = pilot_slots_left(db, row, now, default_cap) if status is AreaStatus.PILOT else None
    return {"pincode": pincode, "model": product.value, "status": status.value, "zone": row.zone,
            "area_names": list(row.area_names or []), "bookable": status in BOOKABLE and left != 0,
            # Decision (handover 10F): the public check says only WHETHER a Pilot slot is left today, never how many
            # (staff lists keep the counts). `null` when the pincode is not in Pilot.
            "slots_available": None if left is None else left > 0}


def require_bookable(db: Session, pincode: str | None, now: datetime, default_cap: int) -> str:
    """Returns the pincode to record on the job, or raises 422 (`pincode_required`, `pincode_invalid`,
    `pincode_not_bookable`, `pilot_cap_reached`). Instant only: Regular bookings are untouched."""
    if pincode is None or not pincode.strip():
        raise _fail(ErrorCode.VALIDATION, "A pincode is required to book.", "pincode_required", field="pincode")
    pincode = valid_pincode(pincode)
    row = db.scalar(select(ServiceAreaPincode).where(ServiceAreaPincode.pincode == pincode).with_for_update())
    if row is None or _status(row, Product.INSTANT) not in BOOKABLE:
        raise _fail(ErrorCode.VALIDATION, "This pincode is not available for booking.", "pincode_not_bookable",
                    field="pincode")
    if _status(row, Product.INSTANT) is AreaStatus.PILOT and pilot_slots_left(db, row, now, default_cap) <= 0:
        raise _fail(ErrorCode.VALIDATION, "Today's booking limit for this pincode is reached.",
                    "pilot_cap_reached", field="pincode")
    return pincode


def join_waitlist(db: Session, *, pincode: str, product: Product, customer_id: str, channel: str, purpose: str,
                  text_version: str, now: datetime) -> ServiceAreaWaitlist:
    pincode = valid_pincode(pincode)
    if not ((channel or "").strip() and (purpose or "").strip() and (text_version or "").strip()):
        raise _fail(ErrorCode.VALIDATION, "The consent (channel, purpose and text version) is required.",
                    "consent_missing")
    row = db.get(ServiceAreaPincode, pincode)
    if row is None:  # CR-A7: an unknown valid pincode is `not_served`, and the interest is stored (never a 404)
        from app.service_area.status import register_unlisted_pincode
        from app.service_area.table import CITY_ID

        row = register_unlisted_pincode(db, pincode, city_id=CITY_ID, now=now)
    if _status(row, product) in BOOKABLE:
        raise _fail(ErrorCode.CONFLICT, "This pincode is already served; book directly.", "pincode_already_served")
    existing = db.scalar(select(ServiceAreaWaitlist).where(
        ServiceAreaWaitlist.pincode == pincode, ServiceAreaWaitlist.product == product.value,
        ServiceAreaWaitlist.customer_id == customer_id))
    if existing is not None:
        raise _fail(ErrorCode.CONFLICT, "You are already on the waitlist for this pincode.", "already_waitlisted")
    entry = ServiceAreaWaitlist(pincode=pincode, product=product.value, customer_id=customer_id,
                                consent_channel=channel.strip(), consent_purpose=purpose.strip(),
                                consent_text_version=text_version.strip(), created_at=now)
    db.add(entry)
    db.flush()
    return entry


def list_pincodes(db: Session, *, zone: str | None, product: Product | None, status: AreaStatus | None,
                  now: datetime, default_cap: int) -> list[dict[str, Any]]:
    rows = db.scalars(select(ServiceAreaPincode).order_by(ServiceAreaPincode.pincode))
    out = []
    for row in rows:
        if zone and row.zone.casefold() != zone.strip().casefold():
            continue
        if status is not None and not any(_status(row, p) is status for p in ([product] if product else Product)):
            continue
        pilot = AreaStatus.PILOT.value in (row.regular_status, row.instant_status)
        out.append({"pincode": row.pincode, "zone": row.zone, "city_id": row.city_id,
                    "area_names": list(row.area_names or []), "regular_status": row.regular_status,
                    "instant_status": row.instant_status, "instant_promotion_blocked": row.instant_promotion_blocked,
                    "pilot_daily_cap": pilot_cap(row, default_cap) if pilot else row.pilot_daily_cap,
                    "pilot_slots_left_today": (pilot_slots_left(db, row, now, default_cap)
                                               if row.instant_status == AreaStatus.PILOT.value else None)})
    return out
