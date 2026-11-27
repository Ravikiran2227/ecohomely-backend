"""Customer intake contract (Module 54). The request forbids unknown fields:
a customer cannot send a worker, status, territory, priority, owner, offer
or dispatch field — those are server-owned."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, StringConstraints,
    ValidatorFunctionWrapHandler, WrapValidator, field_serializer, model_serializer, model_validator,
)

from app.customers.service import BOOKING_POLICY
from app.jobs.enums import JobStatus
from app.jobs.models import Job

PackageName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Address = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Area = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Instructions = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
# T-M1a: the service-area pincode of the booking (read only when SERVICE_AREA_STATUS_ENFORCEMENT_ENABLED is on).
Pincode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[1-9][0-9]{5}$")]
ServiceId = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=100)]
Duration = Annotated[int, Field(strict=True, ge=BOOKING_POLICY.min_duration_minutes,
                                le=BOOKING_POLICY.max_duration_minutes)]

PackageId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Quantity = Annotated[int, Field(strict=True, ge=1)]
CouponCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=32)]

# `Idempotency-Key` header: 8–128 visible characters, no spaces.
IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9._:-]{8,128}$"


class CustomerJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_id: ServiceId
    package_name: PackageName
    scheduled_at: AwareDatetime  # an explicit offset is required
    estimated_duration_minutes: Duration
    address: Address
    area: Area
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    instructions: Instructions | None = None
    pincode: Pincode | None = None

    @model_validator(mode="after")
    def _not_null_island(self) -> "CustomerJobRequest":
        if self.latitude == 0 and self.longitude == 0:
            raise ValueError("latitude and longitude cannot both be 0.")
        if self.instructions == "":
            self.instructions = None
        return self


class PackageJobRequest(BaseModel):
    """Phase 8B-1: a booking by catalog package (`app/packages/catalog.py`).
    The server resolves the package version and owns the duration, so a
    `package_name` or `estimated_duration_minutes` here is an unknown field
    (no mixing with the Module 54 form). Quantity bounds beyond >= 1 come
    from the package version."""

    model_config = ConfigDict(extra="forbid")

    service_id: ServiceId
    package_id: PackageId
    quantity: Quantity
    # An explicit offset is required. CR-A7 (handover 10I): optional for an ASAP booking (the server then sets the
    # visit time, `instant_asap_lead_minutes` from now); required for a scheduled one.
    scheduled_at: AwareDatetime | None = None
    address: Address
    area: Area
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    instructions: Instructions | None = None
    pincode: Pincode | None = None
    # T-M1b (contract E-42): the MVP books ASAP only; scheduled is refused unless the setting is on.
    timing: Literal["asap", "scheduled"] = "asap"
    # Coupons (contract 17.2 E-363; additive): a code validated with E-362; read only while COUPONS_ENABLED.
    coupon_code: CouponCode | None = None

    @model_validator(mode="after")
    def _not_null_island(self) -> "PackageJobRequest":
        if self.latitude == 0 and self.longitude == 0:
            raise ValueError("latitude and longitude cannot both be 0.")
        if self.timing == "scheduled" and self.scheduled_at is None:
            raise ValueError("scheduled_at is required for a scheduled booking.")
        if self.instructions == "":
            self.instructions = None
        return self


def _select_booking_form(value: Any, _: ValidatorFunctionWrapHandler) -> CustomerJobRequest | PackageJobRequest:
    """The form is chosen BEFORE validation, so each body is validated by
    exactly one model: a JSON object with `package_id` is a package booking;
    anything else is the unchanged Module 54 request, validated as FastAPI
    validates a model body (`from_attributes`) — the same error loc / msg /
    type as before, and still reported together with header errors."""
    if isinstance(value, dict) and "package_id" in value:
        return PackageJobRequest.model_validate(value)
    return CustomerJobRequest.model_validate(value, from_attributes=True)


# The customer booking body: the Module 54 request or a package booking.
CustomerBookingBody = Annotated[Any, WrapValidator(_select_booking_form)]


class CustomerJobResponse(BaseModel):
    """What a customer sees of their job. No owner, worker, territory,
    offer or dispatch data. Phase 8B-1: a package-based job also shows its
    `package_id`, `package_version` and `quantity`; a legacy job's response
    omits them (exactly the Module 54 fields)."""

    id: str
    status: JobStatus
    service_category: str
    package_name: str
    instructions: str | None
    address: str
    area: str
    latitude: float
    longitude: float
    scheduled_at: datetime
    estimated_duration_minutes: int
    created_at: datetime
    updated_at: datetime
    package_id: str | None = None
    package_version: int | None = None
    quantity: int | None = None
    # Instant Cycle 2 (omitted when absent): the frozen price and, while the
    # booking awaits payment, what the client needs to open the checkout.
    price: "BookingPrice | None" = None
    payment: "CheckoutPayment | None" = None
    # T-M2 (contract v0.6 E-42; additive): every payment of the job by kind; at booking it holds the advance. The
    # single `payment` above stays for earlier clients. Omitted while the job has no payment.
    payments: "list[JobPaymentItem] | None" = None
    # S1-T2 (PROPOSED contract R1 section 1; additive): `scheduled` for a scheduled booking; OMITTED for ASAP and earlier
    # jobs (absent = ASAP), so every existing shape is unchanged.
    booking_timing: str | None = None

    @field_serializer("scheduled_at", "created_at", "updated_at")
    def _as_utc(self, value: datetime) -> str:
        # Always emit an explicit offset; naive values (SQLite) are UTC.
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()

    @model_serializer(mode="wrap")
    def _omit_package_fields_for_legacy_jobs(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self.package_id is None:
            for name in ("package_id", "package_version", "quantity"):
                data.pop(name, None)
        for name in ("price", "payment", "payments", "booking_timing"):
            if data.get(name, 0) is None:
                data.pop(name)
        return data

    @classmethod
    def from_job(cls, job: Job) -> "CustomerJobResponse":
        return cls(
            id=job.id, status=JobStatus(job.status), service_category=job.service_category,
            package_name=job.package_name, instructions=job.instructions, address=job.address, area=job.area,
            latitude=job.latitude, longitude=job.longitude, scheduled_at=job.scheduled_at,
            estimated_duration_minutes=job.estimated_duration_minutes, created_at=job.created_at,
            updated_at=job.updated_at, package_id=job.package_id, package_version=job.package_version,
            quantity=job.quantity, price=booking_price(job), payment=checkout_payment(object_session(job), job),
            payments=job_payments(object_session(job), job),
            booking_timing="scheduled" if job.booking_timing == "scheduled" else None,
        )


class CustomerJobPage(BaseModel):
    items: list[CustomerJobResponse]
    limit: int
    offset: int
    total: int
    has_more: bool


from sqlalchemy.orm import object_session  # noqa: E402 - after the models that the views import

from app.payments.views import (  # noqa: E402
    BookingPrice, CheckoutPayment, JobPaymentItem, booking_price, checkout_payment, job_payments,
)

CustomerJobResponse.model_rebuild()
