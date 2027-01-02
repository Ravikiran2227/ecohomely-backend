"""Customer-facing booking API (Module 55B) — `/api/v1/customer/...`.

The Customer App's own namespace, additive to Module 54 (whose
`/api/v1/dev/customer/...` routes are unchanged). It reuses Module 54 as is:
the customer-account principal (`get_current_customer`), the request and
response contract, `Idempotency-Key`, and `create_customer_job` with its
`BookingPolicy` and window rules. Nothing here validates, assigns a
territory (unless INSTANT_AUTO_TERRITORY), offers or dispatches: a created
job is REQUESTED for Operations.

Identity: the authenticated customer decides the owner; the request body
cannot name one (`extra="forbid"`). Module 55E-1: the customer comes from
`app/customers/identity.CurrentCustomer` — the configured
`CustomerIdentityProvider` (the dev customer-account principal in
development/test, verified Firebase ID tokens in production) — and these
routes are mounted whenever such a provider exists. Ownership is unchanged.

Module 55E-2 adds `POST /customer/session`: the verified identity's customer
account — resolved by its Firebase UID mapping, or created on the first
session (name required). The phone never links an existing account.

Module 55C adds the customer-safe reads (`GET /customer/jobs`,
`/customer/jobs/{id}`, `/customer/jobs/{id}/timeline`): the same ownership
as Module 54 (`customer_jobs`, `owned_job`), answered through the projection
in `app/customers/projection.py` — never the raw job or its events.

Module 55D adds the customer's completion view and decision
(`GET /customer/jobs/{id}/completion`, `POST /customer/jobs/{id}/confirmation`):
the existing `CustomerDecision` contract and `record_customer_decision`
state transitions, owned through the customer-account principal (D4
Option A). The per-job dev route `/dev/customer/jobs/{id}/confirmation` is
unchanged.

M8 (store compliance) adds `GET /customer/account/deletion`: READ-ONLY
account-deletion eligibility (`app/customers/account_deletion.py`). There is
no deletion command; nothing is deleted or changed."""

from datetime import timedelta
from typing import Annotated, Literal

from sqlalchemy.orm import Session
from fastapi import APIRouter, Body, Request, Response
from pydantic import BaseModel

from app.core.clock import Now
from app.customers import service
from app.customers.account_deletion import AccountDeletionStatus, deletion_status
from app.customers.booking_schemas import (
    CustomerBookingDetail, CustomerBookingPage, CustomerBookingSummary, CustomerTimelineItem,
    CustomerTimelineResponse,
)
from app.customers.completion_projection import (
    CustomerCompletionResponse, CustomerDecisionResult, completion_view,
)
from app.customers.projection import timeline_for
from app.customers.identity import CurrentCustomer, CurrentCustomerIdentity
from app.customers.router import (
    DEFAULT_LIMIT, IdempotencyKey, LaunchedPackageServices, Limit, Offset, ServiceArea,
)
from app.customers.schemas import CustomerBookingBody, CustomerJobResponse, PackageJobRequest
from app.customers.service import BOOKING_POLICY
from app.customers.session_schemas import CustomerSessionRequest, CustomerSessionResponse
from app.customers.session_service import NameRequired, PhoneInUse, bootstrap_session
from app.core.errors import ApiError, ErrorCode
from app.eligibility.catalog import SERVICES
from app.jobs import completion
from app.jobs.completion_schemas import CustomerDecision
from app.packages.catalog import PackageVersion, active_packages
from app.instant_settings import service as instant_settings
from app.schedule.service import SCHEDULE_TIMEZONE
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/customer", tags=["customer"])


class CatalogService(BaseModel):
    id: str
    name: str


class ServiceTimezone(BaseModel):
    name: str
    utc_offset_minutes: int


class CatalogBookingPolicy(BaseModel):
    """The booking rules the backend enforces on creation, for the UI to
    guide the customer. The backend re-checks every one of them."""

    min_lead_minutes: int
    max_horizon_minutes: int
    min_duration_minutes: int
    max_duration_minutes: int
    # The service window [scheduled_at, + duration) must start and end on
    # the same local date in this timezone.
    service_timezone: ServiceTimezone
    same_local_date: bool


class PackagePrice(BaseModel):
    """Instant contract v1: a package version's price, exclusive of GST, in
    integer minor units (paise). `status`: `provisional` (placeholder, not
    Owner-approved) or `final`."""

    currency: str
    base_minor: int
    additional_unit_minor: int | None
    gst_rate_bps: int
    status: Literal["provisional", "final"]


class CatalogPackage(BaseModel):
    """Phase 8B-1: a launched service's package, customer-safe. Durations are
    the server's (provisional; not operationally validated). No content,
    checklist or activation data. Instant contract v1: `price` only while
    INSTANT_PRICING_ENABLED is on (and a price is defined); otherwise left
    unset and omitted, so the response is exactly the Phase 8B-1 one."""

    id: str
    version: int
    service_id: str
    name: str
    first_unit_minutes: int
    additional_unit_minutes: int | None
    maximum_quantity: int
    price: PackagePrice | None = None


class CustomerCatalogResponse(BaseModel):
    services: list[CatalogService]
    # Set only when a package service is launched; otherwise left unset and
    # omitted, so the response is exactly the Module 55B one.
    packages: list[CatalogPackage] | None = None
    booking_policy: CatalogBookingPolicy


def _minutes(value: timedelta) -> int:
    return int(value.total_seconds() // 60)


def _catalog_package(db: Session, v: PackageVersion, pricing_enabled: bool, gst_rate_bps: int) -> CatalogPackage:
    extra: dict[str, PackagePrice] = {}
    entry = instant_settings.price_for(db, v.package_id, v.version) if pricing_enabled else None
    if entry is not None:
        extra["price"] = PackagePrice(currency=entry.currency, base_minor=entry.base_minor,
                                      additional_unit_minor=entry.additional_unit_minor,
                                      gst_rate_bps=gst_rate_bps, status=entry.status)
    return CatalogPackage(id=v.package_id, version=v.version, service_id=v.service_id, name=v.display_name,
                          first_unit_minutes=v.first_unit_minutes, additional_unit_minutes=v.additional_unit_minutes,
                          maximum_quantity=v.maximum_quantity, **extra)


@router.get("/catalog", response_model=CustomerCatalogResponse, response_model_exclude_unset=True)
def get_catalog(request: Request, _: CurrentCustomer, launched: LaunchedPackageServices,
                db: DbSession) -> CustomerCatalogResponse:
    """The bookable services and the booking policy, from the backend's own
    catalog and `BookingPolicy`. The four services take the customer's
    `package_name` (Module 54 contract). Phase 8B-1: a launched package
    service (Bathroom Cleaning, behind its settings flag) is appended with
    its active packages; while none is launched, `packages` is omitted.
    Instant contract v1: with INSTANT_PRICING_ENABLED each package carries
    its `price`; while off, `price` is omitted (unchanged response)."""
    settings = request.app.state.settings
    offset = SCHEDULE_TIMEZONE.utcoffset(None)
    extra: dict[str, list[CatalogPackage]] = {}
    if launched:
        extra["packages"] = [
            _catalog_package(db, v, settings.instant_pricing_enabled, settings.instant_gst_rate_bps)
            for service_id in launched for v in active_packages(service_id)
        ]
    return CustomerCatalogResponse(
        services=[CatalogService(id=service_id, name=name)
                  for service_id, name in {**SERVICES, **launched}.items()],
        **extra,
        booking_policy=CatalogBookingPolicy(
            min_lead_minutes=_minutes(BOOKING_POLICY.min_lead),
            max_horizon_minutes=_minutes(BOOKING_POLICY.max_horizon),
            min_duration_minutes=BOOKING_POLICY.min_duration_minutes,
            max_duration_minutes=BOOKING_POLICY.max_duration_minutes,
            service_timezone=ServiceTimezone(name=SCHEDULE_TIMEZONE.tzname(None) or "",
                                             utc_offset_minutes=_minutes(offset)),
            same_local_date=True,
        ),
    )


@router.post("/jobs", response_model=CustomerJobResponse, status_code=201)
def create_job(body: Annotated[CustomerBookingBody, Body()], key: IdempotencyKey, customer: CurrentCustomer,
               db: DbSession, now: Now, request: Request, response: Response,
               launched: LaunchedPackageServices, service_area: ServiceArea) -> CustomerJobResponse:
    """Module 54 creation for the authenticated customer. 201: a new
    REQUESTED job. 200: the original job of an earlier request with the same
    key and body (nothing written). 409: the key was used for a different
    body. 422: invalid body, unknown field, booking-policy violation or
    invalid/missing `Idempotency-Key`. 401/403: no/unknown or inactive
    customer, or any other principal.

    Phase 8B-1: a body with `package_id` is a package booking (launched
    package services only; server-owned duration); any other body is the
    unchanged Module 54 request.

    Instant contract v1: with INSTANT_AUTO_TERRITORY a new job's territory
    is derived from the pin (`service._auto_territory`); off, unchanged."""
    from app.marketing.coupons import min_payable  # local: the coupons module imports the customer modules

    settings = request.app.state.settings
    auto_territory = settings.instant_auto_territory
    # Instant Cycle 2: frozen price, payment order, cancellation policy (all off by default).
    extras = service.BookingExtras(
        pricing_enabled=settings.instant_pricing_enabled, gst_rate_bps=settings.instant_gst_rate_bps,
        payment_provider=getattr(request.app.state, "payment_provider", None) if settings.instant_payments_enabled
        else None,
        freeze_cancellation_policy=settings.instant_cancellation_enabled,
        payment_expiry_minutes=settings.instant_payment_expiry_minutes,
        pilot_default_cap=(settings.service_area_pilot_daily_cap_default
                           if settings.service_area_status_enforcement_enabled else None),
        scheduled_booking_enabled=settings.instant_scheduled_booking_enabled,
        asap_lead_minutes=settings.instant_asap_lead_minutes,
        scheduled_min_notice_minutes=settings.instant_scheduled_min_notice_minutes,
        coupons_enabled=settings.marketing_enabled and settings.coupons_enabled,
        coupon_min_payable_minor=min_payable(settings),
        territory_from_pincode=settings.instant_territory_from_pincode)
    if isinstance(body, PackageJobRequest):
        job, created = service.create_package_job(db, customer, key, body.model_dump(), now, launched,
                                                  service_area=service_area, auto_territory=auto_territory,
                                                  extras=extras)
    else:
        job, created = service.create_customer_job(db, customer, key, body.model_dump(), now, launched,
                                                   service_area=service_area, auto_territory=auto_territory,
                                                   extras=extras)
    if not created:
        response.status_code = 200
    return CustomerJobResponse.from_job(job)


# --- Module 55C: customer-safe reads ------------------------------------------------------------------


@router.get("/jobs", response_model=CustomerBookingPage)
def list_jobs(customer: CurrentCustomer, db: DbSession, limit: Limit = DEFAULT_LIMIT,
              offset: Offset = 0) -> CustomerBookingPage:
    """The authenticated customer's own bookings, newest first, as
    customer-safe summaries. Ownership comes from the principal only."""
    jobs, total = service.customer_jobs(db, customer.id, limit, offset)
    return CustomerBookingPage(items=[CustomerBookingSummary.from_job(j) for j in jobs], limit=limit,
                               offset=offset, total=total, has_more=offset + len(jobs) < total)


@router.get("/jobs/{job_id}", response_model=CustomerBookingDetail)
def get_job(job_id: str, customer: CurrentCustomer, db: DbSession, now: Now) -> CustomerBookingDetail:
    """One own booking. 404 unknown; 403 another customer's (Module 54). T-M2b (E-56): once a partner is assigned, the
    professional carries the verified badge and the photo as a signed 300 s URL."""
    return CustomerBookingDetail.from_job(service.owned_job(db, customer.id, job_id), now)


@router.get("/jobs/{job_id}/timeline", response_model=CustomerTimelineResponse)
def get_timeline(job_id: str, customer: CurrentCustomer, db: DbSession) -> CustomerTimelineResponse:
    """The booking's customer-visible milestones, oldest first. 404 / 403
    as for the booking."""
    job = service.owned_job(db, customer.id, job_id)
    return CustomerTimelineResponse(items=[CustomerTimelineItem.from_projection(i) for i in timeline_for(db, job.id)])


# --- Module 55D: completion view and customer decision ----------------------------------------------


@router.get("/jobs/{job_id}/completion", response_model=CustomerCompletionResponse)
def get_completion(job_id: str, customer: CurrentCustomer, db: DbSession) -> CustomerCompletionResponse:
    """The evidence summary and the confirmation state (with `can_decide`).
    Both null until the worker submits evidence. 404 / 403 as for the
    booking."""
    return completion_view(db, service.owned_job(db, customer.id, job_id))


@router.post("/jobs/{job_id}/confirmation", response_model=CustomerDecisionResult)
def decide_confirmation(job_id: str, body: CustomerDecision, customer: CurrentCustomer, db: DbSession,
                        now: Now) -> CustomerDecisionResult:
    """The existing customer decision for the authenticated customer's own
    job (`record_customer_decision`, unchanged transitions):
    `confirmed` -> EVIDENCE_SUBMITTED -> CUSTOMER_CONFIRMATION -> QUALITY_REVIEW;
    `declined` (reason required) -> recorded, the job stays EVIDENCE_SUBMITTED.
    404 unknown · 403 another customer's · 409 not awaiting a decision (or a
    concurrent change) · 422 invalid body. The events name the customer
    account as actor."""
    job = service.owned_job(db, customer.id, job_id)
    completion.record_customer_decision(db, job, confirmed=body.decision == "confirmed", reason=body.reason,
                                        now=now, actor=service.customer_actor(customer.id))
    return CustomerDecisionResult(booking=CustomerBookingDetail.from_job(job), completion=completion_view(db, job))


# --- Module 55E-2: session bootstrap ------------------------------------------------------------------

PHONE_IN_USE = "phone_in_use"


@router.post("/session", response_model=CustomerSessionResponse)
def start_session(identity: CurrentCustomerIdentity, db: DbSession, response: Response, request: Request, now: Now,
                  body: Annotated[CustomerSessionRequest | None, Body()] = None) -> CustomerSessionResponse:
    """The verified identity's customer account (idempotent per Firebase UID).

    200: the account already mapped to this UID (its name and stored phone
    are never changed here). 201: a new account for a new UID — `name`
    required (422 `name_required` otherwise), the phone taken from the
    verified token. 409 `phone_in_use` (`error.details.reason`): a new UID
    whose verified phone already belongs to another customer — nothing is
    linked or written. 401 / 403: no or invalid credentials, unknown dev
    account, inactive customer (Module 54 / 55E-1). In dev mode it returns
    the dev customer account, never creating one."""
    name = body.name if body is not None else None
    try:
        customer, created = bootstrap_session(db, identity, name)
    except NameRequired:
        raise ApiError(ErrorCode.VALIDATION, "Request validation failed.", details=[{
            "loc": ["body", "name"], "msg": "A name is required to create your customer account.",
            "type": "name_required"}]) from None
    except PhoneInUse:
        raise ApiError(ErrorCode.CONFLICT, "This phone number is already registered to another customer account.",
                       details={"reason": PHONE_IN_USE}) from None
    if created:
        response.status_code = 201
        referral_code = body.referral_code if body is not None else None
        if referral_code is not None:
            from app.marketing import referrals  # local: the marketing modules import the customer modules

            if referrals.enabled(request.app.state.settings):  # contract 17.3: at sign-up only, never an error
                referrals.record_signup(db, customer, referral_code, now)
    return CustomerSessionResponse.from_customer(customer)


# --- M8: account-deletion eligibility (read only) ---------------------------------------------------


@router.get("/account/deletion", response_model=AccountDeletionStatus)
def get_account_deletion(customer: CurrentCustomer, db: DbSession) -> AccountDeletionStatus:
    """Whether the authenticated customer could ask for account deletion.
    READ ONLY: nothing is deleted, anonymised or changed. `available` stays
    false until the Owner approves the data-retention policy and a deletion
    command; `active_bookings` counts the customer's bookings that are not
    completed (deletion is blocked while any exists). 401 / 403 as for every
    customer route."""
    return deletion_status(db, customer.id)
