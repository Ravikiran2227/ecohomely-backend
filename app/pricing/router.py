"""Instant contract v1: `GET /api/v1/customer/quote` — the price of a catalog
package at a quantity, for the authenticated customer (the same principal as
`GET /customer/catalog`).

Mounted ONLY when `INSTANT_PRICING_ENABLED=true` (`create_app`); while off,
the route does not exist (404, exactly like any unknown path). Read-only:
nothing is written, reserved or frozen on a job (Cycle 2).

Validation mirrors package booking (`create_package_job`), on the query
instead of the body: a package of a launched package service, its current
version active, 1 <= quantity <= its maximum, and its server-owned duration
inside `BookingPolicy`. Each refusal is a 422 in the request-validation
shape (`loc` / `msg` / `type`, with the same `type` values as booking)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from app.core.errors import ApiError, ErrorCode
from app.customers.router import LaunchedPackageServices
from app.customers.service import BOOKING_POLICY
from app.customers.identity import CurrentCustomer
from app.packages.catalog import current_version, duration_minutes
from app.instant_settings import service as instant_settings
from app.instant_settings.discounts import next_booking_discount_minor
from app.pricing import price_book
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/customer", tags=["customer"])


class QuoteResponse(BaseModel):
    package_id: str
    package_version: int
    quantity: int
    subtotal_minor: int
    gst_minor: int
    total_minor: int
    currency: str
    price_status: Literal["provisional", "final"]
    # T-M1b (contract E-37): the 50/50 split, advance_minor = ceil(total / 2).
    advance_minor: int
    balance_minor: int
    split_rule: str = price_book.SPLIT_RULE
    # The first-bookings discount already taken off `subtotal_minor`; absent when there is none.
    discount_minor: int | None = None


def _query_error(loc: str, message: str, kind: str) -> ApiError:
    return ApiError(ErrorCode.VALIDATION, "Request validation failed.",
                    details=[{"loc": ["query", loc], "msg": message, "type": kind}])


PackageIdQuery = Annotated[str, Query(min_length=1, max_length=100)]
QuantityQuery = Annotated[int, Query(ge=1)]


@router.get("/quote", response_model=QuoteResponse, response_model_exclude_none=True)
def get_quote(request: Request, customer: CurrentCustomer, db: DbSession, launched: LaunchedPackageServices,
              package_id: PackageIdQuery, quantity: QuantityQuery) -> QuoteResponse:
    package_id = package_id.strip()
    version = current_version(package_id)
    if version is None or version.service_id not in launched:
        raise _query_error("package_id", "Unknown package.", "package_unknown")
    if not version.active:
        raise _query_error("package_id", "This package is not available.", "package_inactive")
    if quantity > version.maximum_quantity:
        raise _query_error("quantity", f"Quantity must be between 1 and {version.maximum_quantity}.",
                           "quantity_out_of_range")
    minutes = duration_minutes(version, quantity)
    if not BOOKING_POLICY.min_duration_minutes <= minutes <= BOOKING_POLICY.max_duration_minutes:
        raise _query_error("quantity", "The package duration is outside the booking policy.",
                           "duration_out_of_range")
    entry = instant_settings.price_for(db, version.package_id, version.version)
    if entry is None:
        raise _query_error("package_id", "No price is defined for this package.", "price_unavailable")
    result = price_book.quote(entry, quantity, request.app.state.settings.instant_gst_rate_bps)
    discount = next_booking_discount_minor(db, customer.id, result.subtotal_minor)
    result = instant_settings.discounted(result, discount)
    return QuoteResponse(discount_minor=discount or None,
                         **{k: v for k, v in result.__dict__.items() if k != "gst_rate_bps"})
