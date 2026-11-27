"""Instant Cycle 2 cancellation routes (INSTANT_CANCELLATION_ENABLED; absent —
404 — while off). Rules: `app/cancellations/service.py`; policy and the
(inactive) fee: `app/cancellations/policy.py`.

Customer (own bookings only):
- `GET  /customer/jobs/{id}/cancellation`  what cancelling now would mean
- `POST /customer/jobs/{id}/cancel`        `{"reason": <CustomerCancellationReason>}`

Operations (`/dev/operations/...` re-mounted at `/operations/...`):
- `POST /operations/jobs/{id}/cancel`      `{"reason": <OperationsCancellationReason>}`
- `POST /operations/jobs/{id}/no-show`     no body
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request
from pydantic import BaseModel, ConfigDict, SerializerFunctionWrapHandler, StringConstraints, field_serializer, model_serializer

from app.auth.dev_actors import OperationsActor
from app.cancellations import service
from app.cancellations.policy import (
    FEE_TABLE_VERSION, MVP_POLICY_VERSION as POLICY_VERSION_MVP, POLICY_VERSION, CustomerCancellationReason,
    OperationsCancellationReason,
)
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.booking_schemas import CustomerBookingDetail
from app.customers.identity import CurrentCustomer, SensitiveCustomer
from app.jobs.operations_router import OperationsJobResponse
from app.payments.models import RequesterType
from app.payments.provider import PaymentProvider
from app.workers.dependencies import DbSession


def _provider(request: Request) -> PaymentProvider | None:
    return getattr(request.app.state, "payment_provider", None)


# --- Customer ----------------------------------------------------------------------------------------

customer_router = APIRouter(prefix="/customer", tags=["customer"])


class CancellationTermsResponse(BaseModel):
    """`fee_active` false: no cancellation fee is approved, so `fee_minor`
    is 0 and `refund_minor` is everything paid. `late`: past `free_until`
    (2 hours before the visit). `blocked_reason` (when not cancellable):
    `already_cancelled` | `service_started` | `finished`."""

    booking_id: str
    cancellable: bool
    blocked_reason: str | None
    policy_version: int
    free_until: datetime
    late: bool
    fee_active: bool
    fee_minor: int
    paid_minor: int
    refund_minor: int
    currency: str | None
    # T-M3 (contract E-91; additive): `allowed` = `cancellable`; the provisional call-out fee kept when the partner already
    # started travelling and the version of that fee table; how the refund is made (automatic | support | staff_review).
    allowed: bool | None = None
    call_out_fee_minor: int | None = None
    fee_table_version: str | None = None
    refund_path: str | None = None

    @field_serializer("free_until")
    def _as_utc(self, value: datetime) -> str:
        aware = value if value.tzinfo else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat()

    @model_serializer(mode="wrap")
    def _omit_mvp_fields_when_off(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """The T-M3 fields exist only under the MVP rules: without them the answer is byte-identical to before."""
        data = handler(self)
        for name in ("allowed", "call_out_fee_minor", "fee_table_version", "refund_path"):
            if data.get(name, 0) is None:
                data.pop(name)
        return data


class CustomerCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: CustomerCancellationReason
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None  # T-M3: `other` needs it


@customer_router.get("/jobs/{job_id}/cancellation", response_model=CancellationTermsResponse)
def get_cancellation_terms(job_id: str, request: Request, customer: CurrentCustomer, db: DbSession,
                           now: Now) -> CancellationTermsResponse:
    """Read-only. 404 unknown · 403 another customer's booking."""
    job = customers.owned_job(db, customer.id, job_id)
    terms = service.terms(db, job, now)
    settings = request.app.state.settings
    if settings.instant_gates_enforced:  # T-M3: the MVP rules (refund by stage, the provisional call-out fee)
        mvp = service.terms_mvp(db, job, RequesterType.CUSTOMER, None, settings.instant_call_out_fee_minor)
        return CancellationTermsResponse(
            booking_id=job.id, cancellable=mvp.allowed, blocked_reason=mvp.blocked_reason,
            policy_version=job.cancellation_policy_version or POLICY_VERSION_MVP, free_until=terms.free_until,
            late=terms.late, fee_active=bool(mvp.call_out_fee_minor), fee_minor=mvp.call_out_fee_minor,
            paid_minor=mvp.paid_minor, refund_minor=mvp.refund_minor, currency=mvp.currency, allowed=mvp.allowed,
            call_out_fee_minor=mvp.call_out_fee_minor,
            fee_table_version=FEE_TABLE_VERSION if mvp.call_out_fee_minor else None, refund_path=mvp.refund_path)
    return CancellationTermsResponse(
        booking_id=job.id, cancellable=terms.cancellable, blocked_reason=terms.blocked_reason,
        policy_version=job.cancellation_policy_version or POLICY_VERSION, free_until=terms.free_until,
        late=terms.late, fee_active=terms.fee_active, fee_minor=terms.fee_minor, paid_minor=terms.paid_minor,
        refund_minor=terms.refund_minor, currency=terms.currency)


@customer_router.post("/jobs/{job_id}/cancel", response_model=CustomerBookingDetail)
def cancel_booking(job_id: str, body: Annotated[CustomerCancelRequest, Body()], customer: SensitiveCustomer,
                   db: DbSession, now: Now, request: Request) -> CustomerBookingDetail:
    """200: the cancelled booking (also for a booking already cancelled).
    404 / 403 as for the booking · 409 `details.reason` `service_started` /
    `finished`, or a concurrent change · 422 invalid reason · 503 the payment
    provider is unavailable for the refund (nothing written). R1 identity
    (O-5): it triggers a refund (a payment action), so the session is
    revocation-checked (401 revoked / disabled, 503 check unavailable)."""
    customers.owned_job(db, customer.id, job_id)
    settings = request.app.state.settings
    if settings.instant_gates_enforced:
        # T-M3 (E-91): the MVP rules. `other` needs a note; from `in_progress` onward 409 `cancel_not_allowed_use_support`.
        if body.reason is CustomerCancellationReason.OTHER and not (body.note or "").strip():
            raise ApiError(ErrorCode.VALIDATION, "A note is required for the reason `other`.",
                           details={"reason": "note_required"})
        job, _ = service.cancel_job_mvp(db, job_id, by=RequesterType.CUSTOMER, by_id=customer.id,
                                        reason=body.reason.value, note=body.note, now=now, provider=_provider(request),
                                        call_out_fee_minor=settings.instant_call_out_fee_minor)
        return CustomerBookingDetail.from_job(job)
    job = service.cancel_job(db, job_id, by=RequesterType.CUSTOMER, by_id=customer.id, reason=body.reason.value,
                             now=now, provider=_provider(request))
    return CustomerBookingDetail.from_job(job)


# --- Operations --------------------------------------------------------------------------------------

operations_router = APIRouter(prefix="/dev/operations/jobs", tags=["dev operations"])


class OperationsCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: OperationsCancellationReason


@operations_router.post("/{job_id}/cancel", response_model=OperationsJobResponse)
def cancel_job_operations(job_id: str, body: Annotated[OperationsCancelRequest, Body()], actor: OperationsActor,
                          db: DbSession, now: Now, request: Request) -> OperationsJobResponse:
    """200 the job, CANCELLED (event `cancelled`, system actor with
    `requested_by`); a captured payment is refunded in full. 404 · 409 the
    visit has started / finished, or a concurrent change · 503 provider."""
    job = service.cancel_job(db, job_id, by=RequesterType.OPERATIONS, by_id=actor.subject,
                             reason=body.reason.value, now=now, provider=_provider(request))
    return OperationsJobResponse.of(job)


@operations_router.post("/{job_id}/no-show", response_model=OperationsJobResponse)
def mark_no_show(job_id: str, actor: OperationsActor, db: DbSession, now: Now) -> OperationsJobResponse:
    """200 the job, NO_SHOW (event `no_show`). Only from EN_ROUTE / ARRIVED
    (409 otherwise). No refund is made automatically."""
    return OperationsJobResponse.of(service.mark_no_show(db, job_id, actor.subject, now))


# --- T-M3: E-92 through the P4 staff roles (mounted INSTEAD of the earlier Operations-role cancel while gates are enforced) ---

from typing import Literal  # noqa: E402

from fastapi import Depends  # noqa: E402

from app.audit.service import record as _audit  # noqa: E402
from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role  # noqa: E402
from app.staff.models import Department  # noqa: E402
from app.staff.models import StaffRole as R  # noqa: E402

staff_cancel_router = APIRouter(prefix="/operations/jobs", tags=["operations"])
CancelActor = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH))]


class StaffCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: OperationsCancellationReason
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


@staff_cancel_router.post("/{job_id}/cancel")
def staff_cancel(job_id: str, body: StaffCancelRequest, actor: CancelActor, db: DbSession, now: Now,
                 request: Request) -> dict[str, Any]:
    """E-92 (IO, DH of D4). 422 `note_required` for `other`. Refund: automatic and FULL for `no_partner_assigned` and any
    code before assignment, and for partner/platform fault before the partner starts travel; from `en_route` onward (and for
    any other code after assignment) NOT automatic: `refund_path: staff_review`, then a two-person refund request (E-95).
    409 when the job is already past the work (or already cancelled: repeating is a no-op)."""
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO}))
    if body.reason_code is OperationsCancellationReason.OTHER and not (body.note or "").strip():
        raise ApiError(ErrorCode.VALIDATION, "A note is required for the reason `other`.",
                       details={"reason": "note_required"})
    job, terms = service.cancel_job_mvp(
        db, job_id, by=RequesterType.OPERATIONS, by_id=actor.subject, reason=body.reason_code.value, note=body.note,
        now=now, provider=_provider(request), call_out_fee_minor=0)
    _audit(db, kind="job.cancelled", actor=actor.subject, subject=f"job:{job_id}", now=now, roles=actor.roles,
           department=Department.D4.value, reason_code=body.reason_code.value,
           after={"refund_path": terms.refund_path, "refund_minor": terms.refund_minor})
    return {**OperationsJobResponse.of(job).model_dump(mode="json"), "refund_path": terms.refund_path,
            "refund_minor": terms.refund_minor}
