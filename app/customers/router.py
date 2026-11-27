"""Customer job intake API (Module 54) — DEVELOPMENT ONLY.

Mounted only with dev auth, like the existing customer decision routes.
Authenticated by the dev customer-ACCOUNT principal
(`dev-customer-account:<customer_id>`): 401 without a token or for an
unknown customer, 403 for an inactive customer and for every other
principal (worker, operations, quality, the per-job `dev-customer:`).
Production customer identity is future scope; it replaces the principal,
not these routes."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app.auth.dev_actors import Actor, ActorRole, get_actor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service
from app.customers.models import Customer
from app.customers.schemas import (
    IDEMPOTENCY_KEY_PATTERN, CustomerJobPage, CustomerJobRequest, CustomerJobResponse,
)
from app.packages.catalog import launched_package_services
from app.service_area.config import ServiceAreaConfig
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/dev/customer/jobs", tags=["dev customer intake"])

DEFAULT_LIMIT = 20
MAX_LIMIT = 50


def get_current_customer(actor: Annotated[Actor, Depends(get_actor)], db: DbSession) -> Customer:
    if actor.role != ActorRole.CUSTOMER_ACCOUNT:
        raise ApiError(ErrorCode.FORBIDDEN, "Only a customer account may use this endpoint.")
    return service.load_active_customer(db, actor.subject)


CurrentCustomer = Annotated[Customer, Depends(get_current_customer)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]


def get_launched_package_services(request: Request) -> dict[str, str]:
    """Phase 8B-1: package services customers may see and book now (the
    `bathroom_cleaning_customer_enabled` setting; off by default)."""
    return launched_package_services(request.app.state.settings.bathroom_cleaning_customer_enabled)


LaunchedPackageServices = Annotated[dict[str, str], Depends(get_launched_package_services)]


def get_service_area(request: Request) -> ServiceAreaConfig | None:
    """M6: the enforced service area; None while enforcement is off."""
    return getattr(request.app.state, "service_area", None)


ServiceArea = Annotated[ServiceAreaConfig | None, Depends(get_service_area)]


@router.post("", response_model=CustomerJobResponse, status_code=201)
def create_job(body: CustomerJobRequest, key: IdempotencyKey, customer: CurrentCustomer, db: DbSession, now: Now,
               response: Response, launched: LaunchedPackageServices,
               service_area: ServiceArea) -> CustomerJobResponse:
    """201: a new REQUESTED job (one `requested` event). 200: the original
    job of an earlier request with the same key and body (nothing written).
    409: the key was used for a different body. 422: invalid body, unknown
    field or invalid/missing `Idempotency-Key`. Nothing is dispatched.
    Phase 8B-1: Module 54 form only; a launched package service answers
    `package_required` (book it through `/customer/jobs`)."""
    job, created = service.create_customer_job(db, customer, key, body.model_dump(), now, launched,
                                               service_area=service_area)
    if not created:
        response.status_code = 200
    return CustomerJobResponse.from_job(job)


Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Offset = Annotated[int, Query(ge=0)]


@router.get("", response_model=CustomerJobPage)
def list_jobs(customer: CurrentCustomer, db: DbSession, limit: Limit = DEFAULT_LIMIT,
              offset: Offset = 0) -> CustomerJobPage:
    """The customer's own jobs, newest first. Read-only."""
    jobs, total = service.customer_jobs(db, customer.id, limit, offset)
    return CustomerJobPage(items=[CustomerJobResponse.from_job(j) for j in jobs], limit=limit, offset=offset,
                           total=total, has_more=offset + len(jobs) < total)


@router.get("/{job_id}", response_model=CustomerJobResponse)
def get_job(job_id: str, customer: CurrentCustomer, db: DbSession) -> CustomerJobResponse:
    """One own job. 404 unknown; 403 another customer's (or a job no
    customer owns)."""
    return CustomerJobResponse.from_job(service.owned_job(db, customer.id, job_id))

