"""Instant Cycle 3: OTP routes (INSTANT_OTP_ENABLED; absent — 404 — while off).

Customer (own bookings):  GET  /customer/jobs/{id}/otp
                          POST /customer/jobs/{id}/otp            {"purpose"} → the code, once
Worker (own jobs):        POST /worker/jobs/{id}/otp/verify       {"purpose", "code"}"""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.auth.dependencies import CurrentWorker
from app.core.clock import Now
from app.core.errors import ErrorCode, error_body
from app.customers import service as customers
from app.customers.identity import CurrentCustomer
from app.jobs.transitions import load_owned_job
from app.otp import service
from app.otp.models import OtpPurpose
from app.workers.dependencies import CurrentWorkerRecord, DbSession


def limits(request: Request) -> service.OtpLimits:
    return service.OtpLimits.from_settings(request.app.state.settings)


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class _Times(BaseModel):
    @field_serializer("*", when_used="always", check_fields=False)
    def _as_utc(self, value: object) -> object:
        return _utc(value) if isinstance(value, datetime) else value


class OtpStateItem(_Times):
    purpose: OtpPurpose
    required: bool
    issuable: bool
    verified: bool
    verified_at: datetime | None
    active_expires_at: datetime | None
    attempts_remaining: int | None
    issues_remaining: int


class CustomerOtpState(BaseModel):
    booking_id: str
    items: list[OtpStateItem]


class OtpIssueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: OtpPurpose


class OtpIssued(_Times):
    purpose: OtpPurpose
    code: str
    expires_at: datetime
    issues_remaining: int


class OtpVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: OtpPurpose
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]


class OtpVerified(_Times):
    purpose: OtpPurpose
    verified: Literal[True] = True
    verified_at: datetime


customer_router = APIRouter(prefix="/customer", tags=["customer"])
worker_router = APIRouter(prefix="/worker", tags=["otp"])


@customer_router.get("/jobs/{job_id}/otp", response_model=CustomerOtpState)
def get_otp_state(job_id: str, request: Request, customer: CurrentCustomer, db: DbSession,
                  now: Now) -> CustomerOtpState:
    """Read-only. Never contains a code. 404 unknown · 403 another customer's."""
    job = customers.owned_job(db, customer.id, job_id)
    items = []
    for purpose in OtpPurpose:
        s = service.state(db, job, purpose, limits(request), now)
        items.append(OtpStateItem(purpose=purpose, required=True, issuable=s.issuable,
                                  verified=s.verified_at is not None, verified_at=s.verified_at,
                                  active_expires_at=s.active_expires_at, attempts_remaining=s.attempts_remaining,
                                  issues_remaining=s.issues_remaining))
    return CustomerOtpState(booking_id=job.id, items=items)


@customer_router.post("/jobs/{job_id}/otp", response_model=OtpIssued, status_code=201)
def issue_otp(job_id: str, body: OtpIssueRequest, request: Request, customer: CurrentCustomer, db: DbSession,
              now: Now) -> OtpIssued:
    """201 a new code (shown once; supersedes the previous one). 409
    `otp_not_issuable` / `otp_already_verified` / `otp_issue_cooldown` /
    `otp_issue_limit`."""
    job = customers.owned_job(db, customer.id, job_id)
    code, row, remaining = service.issue(db, job, customer.id, body.purpose, limits(request), now)
    return OtpIssued(purpose=body.purpose, code=code, expires_at=row.expires_at, issues_remaining=remaining)


@worker_router.post("/jobs/{job_id}/otp/verify", response_model=OtpVerified,
                    responses={422: {"description": "otp_invalid (attempts_remaining)"}})
def verify_otp(job_id: str, body: OtpVerifyRequest, request: Request, identity: CurrentWorker,
               _: CurrentWorkerRecord, db: DbSession, now: Now) -> OtpVerified | JSONResponse:
    """200 verified (idempotent). 422 `otp_invalid` — returned, not raised,
    so the counted attempt is committed. 409 `otp_not_issued` / `otp_expired`
    / `otp_locked` / `otp_not_verifiable`. 404 / 403 as worker jobs."""
    job = load_owned_job(db, job_id, identity)
    try:
        row = service.verify(db, job, identity.worker_id, body.purpose, body.code, limits(request), now)
    except service.OtpInvalid as exc:
        return JSONResponse(error_body(ErrorCode.VALIDATION, "That code is not correct.",
                                       {"reason": "otp_invalid", "purpose": body.purpose.value,
                                        "attempts_remaining": exc.attempts_remaining}), status_code=422)
    assert row.verified_at is not None
    return OtpVerified(purpose=body.purpose, verified_at=row.verified_at)
