"""Customer job intake (Module 54): the front door into the existing
dispatch flow.

    customer request ──► REQUESTED ──(operations validate)──► VALIDATED ──► READY_FOR_DISPATCH
                         `requested`                         `validated`   `dispatch_ready`

Creation (`create_customer_job`) inserts a REQUESTED job owned by the
authenticated customer, with its `requested` event, in one transaction.
Invalid input is a 422 and creates nothing (there is no INVALID status).
Idempotency: one job per customer + `Idempotency-Key`, enforced by the
`uq_jobs_customer_id_idempotency_key` index; a replay returns the original
job, a different body under the same key is a 409.

Validation (`validate_customer_job`) is an explicit operations command: on
the job as it is NOW, every check below, then REQUESTED -> VALIDATED ->
READY_FOR_DISPATCH with their two events, in one transaction. Any failure
leaves the job REQUESTED with nothing written.

Neither ever consults or touches workers, eligibility, availability,
capacity, schedules, offers or `DispatchService`: the output is a
dispatchable job for the existing Dispatch Queue (M52) / context (M48) /
explicit dispatch (M49), nothing more."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.customers.models import Customer
from app.eligibility.catalog import SERVICES, service_name, worker_service_for
from app.eligibility.service import service_id_for
from app.jobs.enums import JobPriority, JobStatus
from app.jobs.events import SYSTEM, JobActor, ActorType, JobEventType, record_job_event
from app.jobs.models import Job
from app.jobs.transitions import compare_and_set
from app.offers.models import JobOffer, OfferStatus
from app.packages.catalog import current_version, duration_minutes
from app.schedule.service import SCHEDULE_TIMEZONE
from app.service_area.booking import require_bookable, valid_pincode
from app.service_area.check import enabled_pincode_at, require_serviceable, single_active_territory_at
from app.service_area.config import ServiceAreaConfig
from app.territories.models import ServiceTerritory
from app.cancellations import policy as cancellation_policy
from app.payments.provider import PaymentProvider
from app.instant_settings import service as instant_settings
from app.instant_settings.discounts import next_booking_discount_minor
from app.pricing import price_book


@dataclass(frozen=True)
class BookingPolicy:
    """The intake policy values, in one place. Not worker policy."""

    min_lead: timedelta = timedelta(minutes=60)
    max_horizon: timedelta = timedelta(days=30)
    min_duration_minutes: int = 30
    max_duration_minutes: int = 480


BOOKING_POLICY = BookingPolicy()


@dataclass(frozen=True)
class BookingExtras:
    """Instant Cycle 2 (Migration Batch A) options of a NEW booking; the
    defaults are "all off", i.e. exactly the earlier behaviour.

    - `pricing_enabled` / `gst_rate_bps` (INSTANT_PRICING_ENABLED): a package
      booking freezes its price-book price on the job (never recomputed).
    - `payment_provider` (INSTANT_PAYMENTS_ENABLED): a package booking must
      have a price (422 `price_unavailable` otherwise), is created
      PAYMENT_PENDING (event `payment_pending`) and gets its provider order.
      Four-service (Module 54) bookings have no price and are unchanged.
    - `freeze_cancellation_policy` (INSTANT_CANCELLATION_ENABLED): every new
      customer booking records the policy version and free window."""

    pricing_enabled: bool = False
    gst_rate_bps: int = 0
    payment_provider: PaymentProvider | None = None
    freeze_cancellation_policy: bool = False
    # Owner decision: an unpaid order expires this long after creation.
    payment_expiry_minutes: int = 15
    # T-M1a (SERVICE_AREA_STATUS_ENFORCEMENT_ENABLED): the default Pilot daily cap; None = the per-pincode
    # statuses are not checked and `pincode` is ignored (exactly the earlier behaviour).
    pilot_default_cap: int | None = None
    # T-M1b (contract E-42): `timing: scheduled` is accepted only while this is on (MVP: ASAP only).
    scheduled_booking_enabled: bool = False
    # CR-A7 (INSTANT_ASAP_LEAD_MINUTES): an ASAP booking without `scheduled_at` gets this visit time from now. It must
    # stay above the 60-minute booking lead plus the time Operations take to validate (the lead is re-checked then).
    asap_lead_minutes: int = 120
    # S1-T2 (INSTANT_SCHEDULED_MIN_NOTICE_MINUTES): a scheduled booking starts at least this long from now (4 h).
    scheduled_min_notice_minutes: int = 240
    # Coupons (contract 17.2 E-363, COUPONS_ENABLED): off = a `coupon_code` is refused (`coupon_not_applicable`).
    coupons_enabled: bool = False
    # COUPON_MIN_PAYABLE_MINOR (OPEN; production refuses COUPONS_ENABLED while unset): the smallest discounted total.
    coupon_min_payable_minor: int = 100  # test value (project-head decision 19 Nov 2026)
    # INSTANT_TERRITORY_FROM_PINCODE: see `_auto_territory`.
    territory_from_pincode: bool = False


NO_EXTRAS = BookingExtras()

NOT_OWNED_MESSAGE = "This job belongs to another customer."
KEY_REUSED_MESSAGE = "This idempotency key was used for a different request."


# --- Customer identity ------------------------------------------------------------------------------


def load_active_customer(db: Session, customer_id: str) -> Customer:
    """401 when no customer account matches the identity; 403 when it is
    inactive (the existing worker-account convention)."""
    customer = db.get(Customer, customer_id)
    if customer is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "No customer account matches this identity.")
    if not customer.active:
        raise ApiError(ErrorCode.FORBIDDEN, "This customer account is inactive.")
    return customer


def customer_actor(customer_id: str) -> JobActor:
    return JobActor(ActorType.CUSTOMER, customer_id)


# --- Creation --------------------------------------------------------------------------------------


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # naive values (SQLite) are UTC


def fingerprint(request: dict[str, Any]) -> str:
    """SHA-256 of the normalised request (trimmed strings, UTC time,
    canonical service id), so retries of the same request match."""
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _request_error(loc: str, message: str, kind: str) -> ApiError:
    """A 422 in the request-validation shape (`loc` / `msg` / `type`)."""
    return ApiError(ErrorCode.VALIDATION, "Request validation failed.",
                    details=[{"loc": ["body", loc], "msg": message, "type": kind}])


def check_new_request(request: dict[str, Any], scheduled_at: datetime, now: datetime) -> None:
    """Creation rules beyond the schema: a catalog service and a schedule
    inside the booking window whose IST window stays on one local date
    (Module 37: a window crossing the local date is never covered, so such
    a job could never be dispatched). Reads no worker data."""
    if request["service_id"] not in SERVICES:
        raise _request_error("service_id", "Unknown service.", "service_unknown")
    _check_schedule(scheduled_at, request["estimated_duration_minutes"], now)


def _check_schedule(scheduled_at: datetime, minutes: int, now: datetime,
                    min_lead: timedelta = BOOKING_POLICY.min_lead) -> None:
    """The booking window and the same-local-date rule, for a service window
    of `minutes` (the request's, or a package's server-owned duration).
    `min_lead`: the customer booking lead time; Operations-coordinated
    re-cleans (Phase 2.4C, U2) pass zero, so only a past time is too soon."""
    if scheduled_at < now + min_lead:
        raise _request_error("scheduled_at", "The scheduled time is too soon.", "schedule_too_soon")
    if scheduled_at > now + BOOKING_POLICY.max_horizon:
        raise _request_error("scheduled_at", "The scheduled time is too far ahead.", "schedule_too_far")
    start = scheduled_at.astimezone(SCHEDULE_TIMEZONE)
    end = (scheduled_at + timedelta(minutes=minutes)).astimezone(SCHEDULE_TIMEZONE)
    if end.date() != start.date():
        raise _request_error("scheduled_at", "The service window must end on the same local date.",
                              "window_crosses_local_date")


def _by_key(db: Session, customer_id: str, key: str) -> Job | None:
    return db.scalar(select(Job).where(Job.customer_id == customer_id, Job.idempotency_key == key))


def _replay(job: Job, key: str, request_fingerprint: str) -> Job:
    if job.request_fingerprint != request_fingerprint:
        raise ApiError(ErrorCode.CONFLICT, KEY_REUSED_MESSAGE, details={"idempotency_key": key})
    return job


def create_customer_job(db: Session, customer: Customer, key: str, request: dict[str, Any],
                        now: datetime, package_services: Mapping[str, str] | None = None, *,
                        service_area: ServiceAreaConfig | None = None,
                        auto_territory: bool = False, extras: BookingExtras = NO_EXTRAS) -> tuple[Job, bool]:
    """Returns (job, created). `request` is the schema-validated body,
    normalised (`service_id` canonical, `scheduled_at` aware). A replay of
    the same key returns the original job before any other check, so a
    retry after the booking window moved on still answers the original.

    Phase 8B-1: a launched package service (`package_services`) is booked
    only by package (`create_package_job`); its Module 54 form is
    `package_required`. Unlaunched, it is an unknown service as before.

    M6: with enforcement on (`service_area`), a NEW booking must also be in
    the service area — checked last, after every existing rule, so a replay
    and every existing error are unchanged. None (off): no check.

    Instant contract v1 (`auto_territory`, INSTANT_AUTO_TERRITORY): see
    `_auto_territory`."""
    scheduled_at = request["scheduled_at"].astimezone(UTC)
    normalised = {**request, "service_id": service_id_for(request["service_id"]),
                  "scheduled_at": scheduled_at.isoformat()}
    if normalised.get("pincode") is None:
        normalised.pop("pincode", None)  # the fingerprint of a booking without a pincode is unchanged
    if normalised.get("timing") == "asap":
        normalised.pop("timing")  # ASAP is the default: the fingerprint of an ASAP booking is unchanged
    request_fingerprint = fingerprint(normalised)

    existing = _by_key(db, customer.id, key)
    if existing is not None:
        return _replay(existing, key, request_fingerprint), False
    if normalised["service_id"] in (package_services or {}):
        raise _request_error("package_id", "This service is booked by package: send package_id and quantity.",
                             "package_required")
    check_new_request(normalised, scheduled_at, now)
    if service_area is not None:
        require_serviceable(db, service_area, normalised["latitude"], normalised["longitude"])
    service_pincode = _check_pincode_status(db, service_area, normalised, extras, now)
    territory_id = _auto_territory(db, service_area, normalised, auto_territory, extras.territory_from_pincode)

    job = Job(
        id=f"job-{uuid4().hex}", customer_id=customer.id, idempotency_key=key,
        request_fingerprint=request_fingerprint, customer_name=customer.name,
        service_category=service_name(normalised["service_id"]), package_name=normalised["package_name"],
        instructions=normalised["instructions"], address=normalised["address"], area=normalised["area"],
        latitude=normalised["latitude"], longitude=normalised["longitude"], scheduled_at=scheduled_at,
        estimated_duration_minutes=normalised["estimated_duration_minutes"], priority=JobPriority.NORMAL.value,
        status=JobStatus.REQUESTED.value, assigned_worker_id=None, territory_id=territory_id,
        service_pincode=service_pincode, created_at=now, updated_at=now,
    )
    _freeze_cancellation_policy(job, extras)
    return _insert_new_job(db, customer, key, request_fingerprint, job, now, _territory_source(service_area))


def create_package_job(db: Session, customer: Customer, key: str, request: dict[str, Any], now: datetime,
                       package_services: Mapping[str, str], *,
                       service_area: ServiceAreaConfig | None = None,
                       auto_territory: bool = False, extras: BookingExtras = NO_EXTRAS) -> tuple[Job, bool]:
    """Phase 8B-1: a booking by catalog package. The same idempotency as
    Module 54 (the fingerprint is of the client request as normalised,
    never of server-derived values, and a replay is answered before any
    catalog check, so it stays valid after the package is deactivated).
    Then: a launched package service; the package's current version (known,
    of that service, active); 1 <= quantity <= its maximum; and the
    server-owned duration through the unchanged booking window and
    same-local-date rules. The job keeps the version, the quantity and a
    snapshot of the package name and duration."""
    if (request.get("timing") == "scheduled" and request.get("scheduled_at") is None
            and extras.scheduled_booking_enabled):
        # S1-T2: a scheduled booking names its time; it never falls back to the ASAP visit time. (Switch off: the
        # existing 422 `scheduled_not_enabled` below answers first, as before.)
        raise _request_error("scheduled_at", "A scheduled booking needs its time.", "scheduled_at_required")
    if request.get("scheduled_at") is None:
        # CR-A7: an ASAP booking without a time. The fingerprint leaves the server-chosen time out (a replay later
        # still matches); the visit time is `asap_lead_minutes` from now, to the minute.
        scheduled_at = (now + timedelta(minutes=extras.asap_lead_minutes)).astimezone(UTC).replace(second=0,
                                                                                                    microsecond=0)
        normalised = {**request, "service_id": service_id_for(request["service_id"])}
        normalised.pop("scheduled_at", None)
    else:
        scheduled_at = request["scheduled_at"].astimezone(UTC)
        normalised = {**request, "service_id": service_id_for(request["service_id"]),
                      "scheduled_at": scheduled_at.isoformat()}
    if normalised.get("pincode") is None:
        normalised.pop("pincode", None)  # the fingerprint of a booking without a pincode is unchanged
    if normalised.get("timing") == "asap":
        normalised.pop("timing")  # ASAP is the default: the fingerprint of an ASAP booking is unchanged
    if normalised.get("coupon_code") is None:
        normalised.pop("coupon_code", None)  # the fingerprint of a booking without a coupon is unchanged
    request_fingerprint = fingerprint(normalised)

    existing = _by_key(db, customer.id, key)
    if existing is not None:
        return _replay(existing, key, request_fingerprint), False

    coupon_code = normalised.get("coupon_code")
    if coupon_code is not None and not extras.coupons_enabled:
        from app.marketing.coupons import not_applicable

        raise not_applicable()
    scheduled = normalised.get("timing") == "scheduled"
    if scheduled and not extras.scheduled_booking_enabled:
        raise ApiError(ErrorCode.VALIDATION, "Scheduled booking is not available yet; book for now (ASAP).",
                       details={"reason": "scheduled_not_enabled", "field": "timing"})
    if scheduled and scheduled_at < now + timedelta(minutes=extras.scheduled_min_notice_minutes):
        # S1-T2: at least 4 hours' notice (the 30-day horizon is the booking window's, `_check_schedule`).
        raise _request_error("scheduled_at", "A scheduled booking needs more notice.", "schedule_notice_too_short")
    service_id = normalised["service_id"]
    if service_id not in package_services:
        raise _request_error("service_id", "Unknown service.", "service_unknown")
    version = current_version(normalised["package_id"])
    if version is None or version.service_id != service_id:
        raise _request_error("package_id", "Unknown package for this service.", "package_unknown")
    if not version.active:
        raise _request_error("package_id", "This package is not available.", "package_inactive")
    quantity = normalised["quantity"]
    if quantity > version.maximum_quantity:
        raise _request_error("quantity", f"Quantity must be between 1 and {version.maximum_quantity}.",
                             "quantity_out_of_range")
    minutes = duration_minutes(version, quantity)
    if not BOOKING_POLICY.min_duration_minutes <= minutes <= BOOKING_POLICY.max_duration_minutes:
        raise _request_error("quantity", "The package duration is outside the booking policy.",
                             "duration_out_of_range")
    _check_schedule(scheduled_at, minutes, now)
    if service_area is not None:  # M6: as in `create_customer_job`
        require_serviceable(db, service_area, normalised["latitude"], normalised["longitude"])
    # S1-T6 (CR-A11h): a scheduled booking uses the Pilot cap of its visit day (422 `pilot_cap_reached` as ASAP).
    service_pincode = _check_pincode_status(db, service_area, normalised, extras, scheduled_at if scheduled else now)
    territory_id = _auto_territory(db, service_area, normalised, auto_territory, extras.territory_from_pincode)
    price = (instant_settings.price_for(db, version.package_id, version.version)
             if extras.pricing_enabled or extras.payment_provider is not None else None)
    if price is None and extras.payment_provider is not None:
        raise _request_error("package_id", "No price is defined for this package.", "price_unavailable")

    job = Job(
        id=f"job-{uuid4().hex}", customer_id=customer.id, idempotency_key=key,
        request_fingerprint=request_fingerprint, customer_name=customer.name,
        service_category=package_services[service_id], package_name=version.display_name,
        instructions=normalised["instructions"], address=normalised["address"], area=normalised["area"],
        latitude=normalised["latitude"], longitude=normalised["longitude"], scheduled_at=scheduled_at,
        estimated_duration_minutes=minutes, priority=JobPriority.NORMAL.value,
        status=JobStatus.REQUESTED.value, assigned_worker_id=None, territory_id=territory_id,
        package_id=version.package_id, package_version=version.version, quantity=quantity,
        service_pincode=service_pincode, created_at=now, updated_at=now,
        booking_timing="scheduled" if scheduled else "asap",
    )
    if price is not None:
        quoted = price_book.quote(price, quantity, extras.gst_rate_bps)
        if coupon_code is None:  # a booking discount never stacks with a coupon (OPEN: owner to confirm)
            quoted = instant_settings.discounted(
                quoted, next_booking_discount_minor(db, customer.id, quoted.subtotal_minor))
        _freeze_price(job, quoted)
        job.price_book_version = instant_settings.book_version(db)
    coupon = None
    if coupon_code is not None:
        # Contract 17.2 E-363 (C2): the discount on the total, the split recomputed on the discounted total; the
        # coupon row stays locked until the reservation below, in this transaction.
        from app.marketing import coupons

        coupon, discount = coupons.apply_to_new_job(db, customer.id, coupon_code, job, service_id,
                                                    version.package_id, normalised.get("pincode"), now,
                                                    extras.coupon_min_payable_minor)
    if extras.payment_provider is not None:
        job.status = JobStatus.PAYMENT_PENDING.value
    _freeze_cancellation_policy(job, extras)
    job, created = _insert_new_job(db, customer, key, request_fingerprint, job, now, _territory_source(service_area))
    if created and coupon is not None:
        coupons.reserve(db, coupon, discount, job, customer.id, now)
    if created and extras.payment_provider is not None:
        # F3 (handover 10F): the booking row, unique per customer and key, has RESERVED the key; only the request
        # that created it calls the provider (a concurrent duplicate waits on the index and then replays). A provider
        # failure is a 503 and the request rolls the booking back, so nothing is left behind.
        from app.payments.service import open_advance_payment  # local: payments imports the job modules

        open_advance_payment(db, job, extras.payment_provider, now, extras.payment_expiry_minutes)
    return job, created


def _freeze_price(job: Job, quote: price_book.Quote) -> None:
    """Cycle 2 §8: the quote, frozen on the job at creation (never recomputed)."""
    job.price_book_version = price_book.PRICE_BOOK_VERSION
    job.price_status = quote.price_status
    job.subtotal_minor = quote.subtotal_minor
    job.gst_rate_bps = quote.gst_rate_bps
    job.gst_minor = quote.gst_minor
    job.total_minor = quote.total_minor
    job.advance_minor = quote.advance_minor  # T-M1b: split rule 50_50_v1
    job.balance_minor = quote.balance_minor
    job.price_currency = quote.currency


def _freeze_cancellation_policy(job: Job, extras: BookingExtras) -> None:
    if extras.freeze_cancellation_policy:
        job.cancellation_policy_version = cancellation_policy.POLICY_VERSION
        job.cancel_free_until = cancellation_policy.free_until(job.scheduled_at)


def _check_pincode_status(db: Session, service_area: ServiceAreaConfig | None, normalised: Mapping[str, Any],
                          extras: BookingExtras, now: datetime) -> str | None:
    """T-M1a / F1: with SERVICE_AREA_STATUS_ENFORCEMENT_ENABLED a NEW Instant booking needs a `pincode` that is the
    one the booking pin is in (boundary check) AND is Live, or Pilot with a free slot today (E-32/E-42). Order: the
    cheap checks first (pincode given and well formed, boundary data present, the pin resolves, it resolves to the
    named pincode); only then the status/cap check, which locks the pincode row. Fail closed throughout. Off: None."""
    if extras.pilot_default_cap is None:
        return None
    named = valid_pincode(normalised.get("pincode") or "") if (normalised.get("pincode") or "").strip() else None
    if named is None:
        return require_bookable(db, None, now, extras.pilot_default_cap)  # 422 `pincode_required`
    if service_area is None:
        raise ApiError(ErrorCode.VALIDATION, "The booking location cannot be checked against the pincode.",
                       details={"reason": "boundary_check_unavailable", "field": "pincode"})
    resolved = enabled_pincode_at(service_area, normalised["latitude"], normalised["longitude"])
    if resolved is None:
        raise ApiError(ErrorCode.VALIDATION, "The booking location is outside the enabled service area.",
                       details={"reason": "location_outside_service_area", "field": "location"})
    if resolved.pincode != named:
        raise ApiError(ErrorCode.VALIDATION, "The pin is not inside the pincode given.",
                       details={"reason": "pincode_mismatch", "field": "pincode"})
    return require_bookable(db, named, now, extras.pilot_default_cap)

AUTO_TERRITORY_SOURCE = "service_area"


def _auto_territory(db: Session, service_area: ServiceAreaConfig | None, normalised: Mapping[str, Any],
                    enabled: bool, from_pincode: bool = False) -> str | None:
    """Instant contract v1 (INSTANT_AUTO_TERRITORY, off by default): a NEW
    job's territory, derived from its booking pin through the enforced M6
    service area — only when exactly one ACTIVE territory matches
    (`single_active_territory_at`); otherwise None and Operations assigns
    it as before (`PUT /operations/jobs/{id}/territory`). The value is the
    one that Ops path would set; it is recorded in the job's `requested`
    event metadata (`territory_id`, `territory_source`), the job's
    append-only audit trail (the Ops path itself records no event). Off,
    or without a service area: None, exactly as before.

    `from_pincode` (INSTANT_TERRITORY_FROM_PINCODE), only while there is no
    service area: the ACTIVE territory coded `T-<pincode>`, else None."""
    if service_area is None:
        pincode = normalised.get("pincode")
        if not from_pincode or not pincode:
            return None
        return db.scalar(select(ServiceTerritory.id).where(ServiceTerritory.code == f"T-{pincode}",
                                                           ServiceTerritory.active.is_(True)))
    if not enabled:
        return None
    territory = single_active_territory_at(db, service_area, normalised["latitude"], normalised["longitude"])
    return territory.id if territory is not None else None


def _territory_source(service_area: ServiceAreaConfig | None) -> str:
    return AUTO_TERRITORY_SOURCE if service_area is not None else "pincode"


def _insert_new_job(db: Session, customer: Customer, key: str, request_fingerprint: str, job: Job,
                    now: datetime, territory_source: str) -> tuple[Job, bool]:
    """Inserts the REQUESTED job and its `requested` event; a concurrent
    duplicate key answers as a replay. A territory set at creation
    (`_auto_territory`) is named in the event's metadata; otherwise the
    event is exactly as before (no metadata)."""
    metadata = ({"territory_id": job.territory_id, "territory_source": territory_source}
                if job.territory_id is not None else None)
    try:
        with db.begin_nested():  # a concurrent duplicate fails here, on the unique index
            db.add(job)
            db.flush()
            initial = JobStatus(job.status)  # REQUESTED, or PAYMENT_PENDING for a booking awaiting payment
            record_job_event(db, job_id=job.id,
                             event_type=(JobEventType.PAYMENT_PENDING if initial == JobStatus.PAYMENT_PENDING
                                         else JobEventType.REQUESTED),
                             actor=customer_actor(customer.id), now=now, to_status=initial, metadata=metadata)
    except IntegrityError:
        winner = _by_key(db, customer.id, key)
        if winner is None:  # not the key: a genuine integrity failure
            raise
        return _replay(winner, key, request_fingerprint), False
    return job, True


# --- Customer reads ----------------------------------------------------------------------------------


def customer_jobs(db: Session, customer_id: str, limit: int, offset: int) -> tuple[list[Job], int]:
    """The customer's own jobs, newest first (`created_at` DESC, `id` DESC)."""
    condition = Job.customer_id == customer_id
    total = db.scalar(select(func.count()).select_from(Job).where(condition)) or 0
    jobs = list(db.scalars(select(Job).where(condition).order_by(Job.created_at.desc(), Job.id.desc())
                           .limit(limit).offset(offset)))
    return jobs, total


def owned_job(db: Session, customer_id: str, job_id: str) -> Job:
    """404 unknown; 403 when another customer's (or no customer's) job."""
    job = db.get(Job, job_id)
    if job is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.")
    if job.customer_id != customer_id:
        raise ApiError(ErrorCode.FORBIDDEN, NOT_OWNED_MESSAGE)
    return job


# --- Operations validation -----------------------------------------------------------------------------


class ValidationFailure:
    CUSTOMER_INACTIVE = "customer_inactive"
    SERVICE_UNKNOWN = "service_unknown"
    SCHEDULE_IN_PAST = "schedule_in_past"
    TERRITORY_MISSING = "territory_missing"
    TERRITORY_INACTIVE = "territory_inactive"


def validation_failures(db: Session, job: Job, now: datetime,
                        min_lead: timedelta = BOOKING_POLICY.min_lead) -> list[str]:
    """Every request check, on current rows: the customer (active), the
    service (in the catalog), the schedule (still outside the booking lead
    time; `min_lead` as in `_check_schedule`) and the territory (set,
    active). Not workers: eligibility, availability, capacity and schedules
    belong to dispatch."""
    failures = []
    customer = db.get(Customer, job.customer_id) if job.customer_id is not None else None
    if customer is None or not customer.active:
        failures.append(ValidationFailure.CUSTOMER_INACTIVE)
    if worker_service_for(job.service_category) not in SERVICES:  # T-I: Bathroom Cleaning = a Cleaning job
        failures.append(ValidationFailure.SERVICE_UNKNOWN)
    if _aware(job.scheduled_at) < now + min_lead:
        failures.append(ValidationFailure.SCHEDULE_IN_PAST)
    territory = db.get(ServiceTerritory, job.territory_id) if job.territory_id is not None else None
    if territory is None:
        failures.append(ValidationFailure.TERRITORY_MISSING)
    elif not territory.active:
        failures.append(ValidationFailure.TERRITORY_INACTIVE)
    return failures


def validate_customer_job(db: Session, job_id: str, operator_id: str, now: datetime,
                          release_window: timedelta | None = None) -> Job:
    """REQUESTED -> VALIDATED -> READY_FOR_DISPATCH in the caller's one
    transaction, or 404 / 409 with nothing written:
      - the job row is re-read and locked (`SELECT … FOR UPDATE OF jobs`;
        SQLite has no row locks) so the checks see current data, not the
        client's. `of=Job`: `Job.assigned_worker` is a joined (LEFT OUTER
        JOIN) load, and PostgreSQL refuses FOR UPDATE on its nullable side;
      - 409 `current_status` unless it is still REQUESTED and unassigned;
      - 409 `validation_failures` per `validation_failures`;
      - each step is the existing guarded `compare_and_set` (a concurrent
        change is a 409) with its own event: `validated`, then
        `dispatch_ready` (not `dispatch_reopened`: a first entry).
    A failure after the first step raises, and the request's transaction
    rolls both back. Nothing is offered or dispatched."""
    job = db.scalar(select(Job).where(Job.id == job_id).with_for_update(of=Job)
                    .execution_options(populate_existing=True))
    if job is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Job not found.")
    if job.status != JobStatus.REQUESTED.value or job.assigned_worker_id is not None:
        raise ApiError(ErrorCode.CONFLICT, "This job is not awaiting validation.",
                       details={"current_status": job.status})
    failures = validation_failures(db, job, now)
    if failures:
        raise ApiError(ErrorCode.CONFLICT, "This job cannot be validated.", details={"validation_failures": failures})
    queue_validated_job(db, job, operator_id, now, hold=held_for_release(job, now, release_window))
    return job


def held_for_release(job: Job, now: datetime, release_window: timedelta | None) -> bool:
    """S1-T2: a SCHEDULED booking enters the Dispatch Queue only `release_window` (24 h) before its start; validated
    earlier, it waits in VALIDATED and the `scheduled_release` task releases it. ASAP jobs are never held."""
    return (release_window is not None and job.booking_timing == "scheduled"
            and _aware(job.scheduled_at) - release_window > now)


def queue_validated_job(db: Session, job: Job, operator_id: str, now: datetime, *, hold: bool = False) -> None:
    """The two guarded steps of a validated job into the Dispatch Queue,
    each with its event: REQUESTED -> VALIDATED (`validated`) ->
    READY_FOR_DISPATCH (`dispatch_ready`, a first entry). The caller has
    locked and checked the job; a concurrent change is a 409. `hold` (S1-T2):
    stop at VALIDATED (a scheduled job outside its release window)."""
    changed = "This job was changed by another request."
    compare_and_set(
        db, job, expected=JobStatus.REQUESTED, target=JobStatus.VALIDATED, now=now, actor=SYSTEM,
        where=[Job.assigned_worker_id.is_(None)], event_type=JobEventType.VALIDATED,
        metadata={"requested_by": operator_id, "territory_id": job.territory_id}, conflict_message=changed,
    )
    if not hold:
        release_validated_job(db, job, operator_id, now)


def release_validated_job(db: Session, job: Job, requested_by: str, now: datetime) -> None:
    """VALIDATED -> READY_FOR_DISPATCH (`dispatch_ready`, a first entry: the dispatch window starts here)."""
    changed = "This job was changed by another request."
    no_pending = ~exists().where(JobOffer.job_id == Job.id, JobOffer.status == OfferStatus.PENDING.value)
    compare_and_set(
        db, job, expected=JobStatus.VALIDATED, target=JobStatus.READY_FOR_DISPATCH, now=now, actor=SYSTEM,
        where=[Job.assigned_worker_id.is_(None), no_pending], event_type=JobEventType.DISPATCH_READY,
        metadata={"requested_by": requested_by}, conflict_message=changed,
    )


def release_due_scheduled_jobs(database: Any, now: datetime, release_window: timedelta,
                               limit: int = 100) -> dict[str, list[str]]:
    """S1-T2 (`scheduled_release` task): every VALIDATED scheduled job whose start is within `release_window` enters
    the Dispatch Queue. Each job is its own transaction (locked, re-checked); a job changed meanwhile is skipped."""
    result: dict[str, list[str]] = {"released": [], "skipped": []}
    with database.session_factory() as session:
        ids = list(session.scalars(
            select(Job.id).where(Job.status == JobStatus.VALIDATED.value, Job.booking_timing == "scheduled",
                                 Job.assigned_worker_id.is_(None), Job.scheduled_at <= now + release_window)
            .order_by(Job.scheduled_at, Job.id).limit(limit)))
    for job_id in ids:
        with database.session_factory() as session:
            job = session.scalar(select(Job).where(Job.id == job_id).with_for_update(of=Job)
                                 .execution_options(populate_existing=True))
            if job is None or job.status != JobStatus.VALIDATED.value or held_for_release(job, now, release_window):
                result["skipped"].append(job_id)
                continue
            try:
                release_validated_job(session, job, "system:scheduled_release", now)
                session.commit()
                result["released"].append(job_id)
            except ApiError:
                session.rollback()
                result["skipped"].append(job_id)
    return result
