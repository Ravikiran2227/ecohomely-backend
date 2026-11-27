"""Instant Cycle 3: extra-work routes (INSTANT_EXTRA_WORK_ENABLED; absent — 404 — while off).

Worker:     POST /worker/jobs/{id}/extra-work (Idempotency-Key) · GET /worker/jobs/{id}/extra-work
            POST /worker/extra-work/{item_id}/withdraw
Customer:   GET  /customer/jobs/{id}/extra-work
            POST /customer/jobs/{id}/extra-work/{item_id}/decision   {"decision", "reason"?}
Operations: GET  /operations/extra-work?status=&job_id=&limit=&offset= · GET /operations/extra-work/{item_id}

No route charges anyone (`charge_status: not_collected`)."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from app.auth.dependencies import CurrentWorker
from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.identity import CurrentCustomer, SensitiveCustomer
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.extra_work import service
from app.extra_work.models import ExtraWorkEvent, ExtraWorkItem, ExtraWorkStatus
from app.jobs.models import Job
from app.jobs.transitions import load_owned_job
from app.pricing.extra_items import MAX_LINES_PER_PROPOSAL, MAX_QUANTITY, catalogue as item_catalogue
from app.workers.dependencies import CurrentWorkerRecord, DbSession

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class _Times(BaseModel):
    @field_serializer("*", when_used="always", check_fields=False)
    def _as_utc(self, value: Any) -> Any:
        return _utc(value) if isinstance(value, datetime) else value


class ExtraWorkProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    description: LongText
    amount_minor: Annotated[int, Field(strict=True, ge=1)]


class PricedLine(BaseModel):
    """T-M3 (rule C2): a catalogue item and a quantity. NO amount: the server prices every line."""

    model_config = ConfigDict(extra="forbid")

    catalogue_item_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    quantity: Annotated[int, Field(strict=True, ge=1, le=MAX_QUANTITY)]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class PricedProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: Annotated[list[PricedLine], Field(min_length=1, max_length=MAX_LINES_PER_PROPOSAL)]


class ExtraWorkDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "declined"]
    reason: Reason | None = None


class ExtraWorkItemResponse(_Times):
    id: str
    job_id: str
    status: ExtraWorkStatus
    title: str
    description: str
    amount_minor: int
    gst_rate_bps: int
    gst_minor: int
    total_minor: int
    currency: str
    charge_status: str
    # T-M3 (rule C2): the server-priced line (null for an item proposed before C2)
    catalogue_item_id: str | None = None
    quantity: int | None = None
    unit_amount_minor: int | None = None
    proposed_at: datetime
    decided_at: datetime | None
    decision_reason: str | None

    @classmethod
    def of(cls, item: ExtraWorkItem) -> "ExtraWorkItemResponse":
        return cls(id=item.id, job_id=item.job_id, status=ExtraWorkStatus(item.status), title=item.title,
                   description=item.description, amount_minor=item.amount_minor, gst_rate_bps=item.gst_rate_bps,
                   gst_minor=item.gst_minor, total_minor=item.total_minor, currency=item.currency,
                   charge_status=item.charge_status, catalogue_item_id=item.catalogue_item_id,
                   quantity=item.quantity, unit_amount_minor=item.unit_amount_minor,
                   proposed_at=item.created_at, decided_at=item.decided_at,
                   decision_reason=item.decision_reason)


class ExtraWorkList(BaseModel):
    job_id: str
    items: list[ExtraWorkItemResponse]
    # T-M3 (E-80): the priced item list with `price_status`, while the server prices extra work; else null
    catalogue: list[dict[str, Any]] | None = None


class ExtraWorkEventResponse(_Times):
    event_type: str
    actor_type: str
    actor_id: str
    details: dict[str, Any] | None
    created_at: datetime

    @classmethod
    def of(cls, e: ExtraWorkEvent) -> "ExtraWorkEventResponse":
        return cls(event_type=e.event_type, actor_type=e.actor_type, actor_id=e.actor_id, details=e.details,
                   created_at=e.created_at)


class OperationsExtraWorkItem(ExtraWorkItemResponse):
    worker_id: str
    job_status: str
    events: list[ExtraWorkEventResponse] = []


class OperationsExtraWorkPage(BaseModel):
    items: list[OperationsExtraWorkItem]
    limit: int
    offset: int
    total: int
    has_more: bool


worker_router = APIRouter(prefix="/worker", tags=["extra work"])
customer_router = APIRouter(prefix="/customer", tags=["customer"])
dev_operations_router = APIRouter(prefix="/dev/operations/extra-work", tags=["dev operations"])


def _priced_proposal(job_id: str, body: PricedProposal, key: str, request: Request, identity: Any, db: Any, now: Any,
                     response: Response) -> dict[str, Any]:
    """T-M3 (rule C2, E-80): the partner picks catalogue items and quantities; the server prices every line."""
    from app.pricing.extra_items import EXTRA_WORK_ITEMS

    unknown = [line.catalogue_item_id for line in body.items if line.catalogue_item_id not in EXTRA_WORK_ITEMS]
    if unknown:
        raise ApiError(ErrorCode.VALIDATION, "This work is not on the priced list.",
                       details={"reason": "item_not_on_list", "catalogue_item_ids": sorted(set(unknown))})
    job = load_owned_job(db, job_id, identity)
    items, created = service.propose_priced(
        db, job, identity.worker_id, key,
        [(EXTRA_WORK_ITEMS[line.catalogue_item_id], line.quantity, line.note) for line in body.items],
        request.app.state.settings.instant_gst_rate_bps, now)
    if not created:
        response.status_code = 200
    return {"job_id": job.id, "items": [ExtraWorkItemResponse.of(i) for i in items]}


@worker_router.post("/jobs/{job_id}/extra-work", response_model=None, status_code=201)
def propose(job_id: str, body: PricedProposal | ExtraWorkProposal, key: IdempotencyKey, request: Request,
            identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession, now: Now,
            response: Response) -> Any:
    """201 proposed · 200 replay. 422 amount above INSTANT_EXTRA_WORK_MAX_MINOR
    (`amount_above_limit`). 409 `job_not_accepting_extra_work` /
    `extra_work_pending` / key reused. 404 / 403 as worker jobs."""
    settings = request.app.state.settings
    # T-M3 (rule C2; INSTANT_GATES_ENFORCED): the body is {items: [{catalogue_item_id, quantity, note?}]} and the SERVER
    # prices it (201 {job_id, items[]}); any amount (the earlier {title, description, amount_minor} body) is refused 422
    # `price_not_accepted`; 422 `item_not_on_list` for work that is not on the list.
    if settings.instant_gates_enforced:
        if isinstance(body, ExtraWorkProposal):
            raise ApiError(ErrorCode.VALIDATION, "The partner never sends a price: pick items from the priced list.",
                           details={"reason": "price_not_accepted"})
        return _priced_proposal(job_id, body, key, request, identity, db, now, response)
    if isinstance(body, PricedProposal):
        raise ApiError(ErrorCode.VALIDATION, "Server-priced extra work is not enabled.",
                       details={"reason": "priced_extra_work_not_enabled"})
    if body.amount_minor > settings.instant_extra_work_max_minor:
        raise ApiError(ErrorCode.VALIDATION, "This amount is above the allowed limit for extra work.",
                       details={"reason": "amount_above_limit", "max_minor": settings.instant_extra_work_max_minor})
    job = load_owned_job(db, job_id, identity)
    item, created = service.propose(db, job, identity.worker_id, key, title=body.title, description=body.description,
                                    amount_minor=body.amount_minor, gst_rate_bps=settings.instant_gst_rate_bps,
                                    now=now)
    if not created:
        response.status_code = 200
    return ExtraWorkItemResponse.of(item)


@worker_router.get("/jobs/{job_id}/extra-work", response_model=ExtraWorkList)
def worker_list(job_id: str, request: Request, identity: CurrentWorker, _: CurrentWorkerRecord,
                db: DbSession) -> ExtraWorkList:
    job = load_owned_job(db, job_id, identity)
    priced = request.app.state.settings.instant_gates_enforced
    return ExtraWorkList(job_id=job.id, items=[ExtraWorkItemResponse.of(i) for i in service.for_job(db, job.id)],
                         catalogue=item_catalogue() if priced else None)


@worker_router.post("/extra-work/{item_id}/withdraw", response_model=ExtraWorkItemResponse)
def withdraw(item_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
             now: Now) -> ExtraWorkItemResponse:
    """404 unknown or another worker's; 409 `extra_work_already_decided`."""
    item = db.get(ExtraWorkItem, item_id)
    if item is None or item.worker_id != identity.worker_id:
        raise ApiError(ErrorCode.NOT_FOUND, "Extra work not found.")
    return ExtraWorkItemResponse.of(service.withdraw(db, item, identity.worker_id, now))


@customer_router.get("/jobs/{job_id}/extra-work", response_model=ExtraWorkList)
def customer_list(job_id: str, customer: CurrentCustomer, db: DbSession) -> ExtraWorkList:
    """404 unknown · 403 another customer's booking."""
    job = customers.owned_job(db, customer.id, job_id)
    return ExtraWorkList(job_id=job.id, items=[ExtraWorkItemResponse.of(i) for i in service.for_job(db, job.id)])


@customer_router.post("/jobs/{job_id}/extra-work/{item_id}/decision", response_model=ExtraWorkItemResponse)
def customer_decide(job_id: str, item_id: str, body: ExtraWorkDecision, request: Request,
                    customer: SensitiveCustomer, db: DbSession, now: Now) -> ExtraWorkItemResponse:
    """The one decision; never a charge. 404 an item of another booking; 409
    `extra_work_already_decided` / `job_not_accepting_extra_work`. R1
    identity (O-5, owner 17 Nov 2026): it approves extra charges, so the
    session is revocation-checked (401 revoked / disabled, 503 check
    unavailable)."""
    job = customers.owned_job(db, customer.id, job_id)
    item = db.get(ExtraWorkItem, item_id)
    if item is None or item.job_id != job.id:
        raise ApiError(ErrorCode.NOT_FOUND, "Extra work not found.")
    decided = service.decide(db, job, item, customer.id, body.decision == "approved", body.reason, now)
    settings = request.app.state.settings
    provider = getattr(request.app.state, "payment_provider", None)
    if settings.instant_gates_enforced and settings.instant_payments_enabled and provider is not None:
        # T-M3 (E-81): when the last pending item is decided, the approved total becomes ONE `extra` payment order.
        service.open_extra_payment_if_ready(db, job, provider, now, settings.instant_balance_order_expiry_minutes)
    return ExtraWorkItemResponse.of(decided)


def _ops_view(db: DbSession, item: ExtraWorkItem, with_events: bool) -> OperationsExtraWorkItem:
    job = db.get(Job, item.job_id)
    assert job is not None
    base = ExtraWorkItemResponse.of(item).model_dump()
    return OperationsExtraWorkItem(**base, worker_id=item.worker_id, job_status=job.status,
                                   events=[ExtraWorkEventResponse.of(e) for e in service.events_for(db, item.id)]
                                   if with_events else [])


def ops_queue(_: OperationsActor, db: DbSession, status: ExtraWorkStatus | None = None,
              job_id: Annotated[str | None, Query(max_length=64)] = None, limit: Limit = 50,
              offset: Offset = 0) -> OperationsExtraWorkPage:
    rows, total = service.queue(db, status=status, job_id=job_id, limit=limit, offset=offset)
    return OperationsExtraWorkPage(items=[_ops_view(db, r, False) for r in rows], limit=limit, offset=offset,
                                   total=total, has_more=offset + len(rows) < total)


def ops_detail(item_id: str, _: OperationsActor, db: DbSession) -> OperationsExtraWorkItem:
    return _ops_view(db, service.load(db, item_id), True)


dev_operations_router.add_api_route("", ops_queue, methods=["GET"], response_model=OperationsExtraWorkPage)
dev_operations_router.add_api_route("/{item_id}", ops_detail, methods=["GET"], response_model=OperationsExtraWorkItem)
