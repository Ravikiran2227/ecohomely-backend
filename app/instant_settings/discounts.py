from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.instant_rules.rules import booking_discount_minor
from app.instant_settings.service import stored
from app.jobs.enums import JobStatus
from app.jobs.models import Job


def next_booking_discount_minor(db: Session, customer_id: str, subtotal_minor: int) -> int:
    """0 until the admin has saved the rules. Cancelled bookings do not use up a discount."""
    settings, row = stored(db)
    if row is None:
        return 0
    earlier = db.scalar(select(func.count()).select_from(Job).where(
        Job.customer_id == customer_id, Job.package_id.is_not(None),
        Job.status != JobStatus.CANCELLED.value)) or 0
    return booking_discount_minor(settings.rules, earlier, subtotal_minor)
