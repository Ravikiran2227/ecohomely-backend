"""Customer-safe booking read contract (Module 55C) — built only from
`app/customers/projection.py`. No raw status, owner, worker id, phone,
workforce type, territory, offer, coordinates, event id, actor or event
metadata is part of any of these models.

Phase 2.4C (additive, D17/D18): a follow-up re-clean visit names the booking
it follows up (`follow_up_of`), and a booking names its latest follow-up
visit (`follow_up_id`). Both are the customer's own bookings; no reviewer
reason, internal note or issue is exposed."""

from datetime import UTC, datetime

from typing import Any

from pydantic import BaseModel, SerializerFunctionWrapHandler, field_serializer, model_serializer
from sqlalchemy.orm import object_session

from app.customers.projection import (
    STAGE_TEXT, Professional, TimelineItem, booking_reference, professional_for, stage_for,
)
from app.jobs.models import Job
from app.payments.views import (
    BookingPayment,
    BookingPrice,
    Cancellation,
    JobPaymentItem,
    booking_payment,
    booking_price,
    cancellation,
    job_payments,
)
from app.reclean.chain import follow_ups_by_parent

# Instant Cycle 2: keys that are left out entirely while they have no value,
# so a booking without price / payment / cancellation is byte-identical to before.
_OPTIONAL = ("price", "payment", "payments", "cancellation", "booking_timing")


def _utc(value: datetime) -> str:
    # Always an explicit offset; naive values (SQLite) are UTC.
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class CustomerStageResponse(BaseModel):
    code: str
    label: str
    description: str


class CustomerProfessionalResponse(BaseModel):
    first_name: str
    service_category: str
    # T-M2b (contract E-56): the verified badge and, on the booking detail, the photo as a signed 300 s URL (null without a
    # verified KYC photo or a KYC store). Never a phone number.
    verified: bool = False
    photo_url: str | None = None

    @classmethod
    def from_projection(cls, professional: Professional | None,
                        now: datetime | None = None) -> "CustomerProfessionalResponse | None":
        if professional is None:
            return None
        url = None
        if now is not None and professional.photo_upload_id is not None:
            from app.customers import photo_urls

            url = photo_urls.sign(professional.photo_upload_id, now)
        return cls(first_name=professional.first_name, service_category=professional.service_category,
                   verified=professional.verified, photo_url=url)


def _latest_follow_up(job: Job) -> str | None:
    session = object_session(job)
    follow_ups = follow_ups_by_parent(session, [job.id]).get(job.id, []) if session else []
    return follow_ups[-1] if follow_ups else None


class CustomerBookingSummary(BaseModel):
    id: str
    reference: str
    service_category: str
    package_name: str
    scheduled_at: datetime
    estimated_duration_minutes: int
    address: str
    area: str
    stage: CustomerStageResponse
    # Null until the job is ACCEPTED.
    professional: CustomerProfessionalResponse | None
    created_at: datetime
    # Phase 2.4C: the booking this follow-up visit follows up; null otherwise.
    follow_up_of: str | None
    # Phase 2.4C: this booking's latest follow-up visit; null when it has none.
    follow_up_id: str | None
    # Instant Cycle 2 (omitted when absent): the price frozen at booking and
    # the payment's state.
    price: BookingPrice | None = None
    payment: BookingPayment | None = None
    # S1-T2 (additive): `scheduled` for a scheduled booking; omitted for ASAP and earlier jobs (absent = ASAP).
    booking_timing: str | None = None

    @field_serializer("scheduled_at", "created_at")
    def _as_utc(self, value: datetime) -> str:
        return _utc(value)

    @model_serializer(mode="wrap")
    def _omit_absent_cycle2_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for name in _OPTIONAL:
            if data.get(name, 0) is None:
                data.pop(name)
        return data

    @classmethod
    def _fields(cls, job: Job, now: datetime | None = None) -> dict[str, object]:
        stage = stage_for(job.status)
        text = STAGE_TEXT[stage]
        return {
            "id": job.id, "reference": booking_reference(job.id), "service_category": job.service_category,
            "package_name": job.package_name, "scheduled_at": job.scheduled_at,
            "estimated_duration_minutes": job.estimated_duration_minutes, "address": job.address,
            "area": job.area,
            "stage": CustomerStageResponse(code=stage.value, label=text.label, description=text.description),
            "professional": CustomerProfessionalResponse.from_projection(professional_for(job), now),
            "created_at": job.created_at,
            "follow_up_of": job.re_clean_of_job_id,
            "follow_up_id": _latest_follow_up(job),
            "price": booking_price(job),
            "payment": booking_payment(object_session(job), job),
            "booking_timing": "scheduled" if job.booking_timing == "scheduled" else None,
        }

    @classmethod
    def from_job(cls, job: Job) -> "CustomerBookingSummary":
        return cls(**cls._fields(job))  # type: ignore[arg-type]


class CustomerBookingDetail(CustomerBookingSummary):
    instructions: str | None
    # Instant Cycle 2 (omitted unless cancelled).
    cancellation: Cancellation | None = None
    # Every payment of the booking (advance, balance, extra), so the invoice lists all that was paid.
    payments: list[JobPaymentItem] | None = None

    @classmethod
    def from_job(cls, job: Job, now: datetime | None = None) -> "CustomerBookingDetail":
        return cls(**cls._fields(job, now), instructions=job.instructions,  # type: ignore[arg-type]
                   cancellation=cancellation(job), payments=job_payments(object_session(job), job))


class CustomerBookingPage(BaseModel):
    items: list[CustomerBookingSummary]
    limit: int
    offset: int
    total: int
    has_more: bool


class CustomerTimelineItem(BaseModel):
    code: str
    label: str
    description: str | None
    occurred_at: datetime

    @field_serializer("occurred_at")
    def _as_utc(self, value: datetime) -> str:
        return _utc(value)

    @classmethod
    def from_projection(cls, item: TimelineItem) -> "CustomerTimelineItem":
        return cls(code=item.milestone.code, label=item.milestone.label, description=item.milestone.description,
                   occurred_at=item.occurred_at)


class CustomerTimelineResponse(BaseModel):
    """Oldest first, in the job history's own order."""

    items: list[CustomerTimelineItem]
