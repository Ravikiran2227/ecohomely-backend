"""Operations offer read API (Module 50) — DEVELOPMENT/OPERATIONS ONLY.

Read-only visibility of dispatch offers for the Management App: a bounded,
paginated list (optional `status` / `job_id` / `worker_id` filters) and one
offer. No existing API serves this: the worker routes are the worker's own
offers only and lazily expire them; the Module 48 dispatch context shows a
job's PENDING offers only.

Read-only means exactly that: these routes only SELECT. They never call
`expire_due_offers*`, `reconcile`, `reopen_for_dispatch` or any transition,
and never write an event. A PENDING offer past `expires_at` stays PENDING;
it is reported with `due: true` (the same condition the existing lazy
expiry uses, the Module 48 term) until an existing write path expires it.

Each item is the existing `OfferResponse`, plus the facts already stored
alongside it: the worker's name / workforce type / active flag (as the
Module 31 covering-workers API exposes them) and the job's current status
and assigned worker. Nothing is calculated except `due` and (Module 51)
`rejectable`. Mounted only with dev auth; `dev-operations:<id>` tokens only.

Module 51 adds the one command on offers, `POST /{offer_id}/reject`: the
existing rejection (`app/offers/service.reject_dispatched_offer` ->
`record_rejection`) for a live PENDING offer of a DISPATCHED job. The GET
routes above stay SELECT-only.

Module 53 adds `POST /{offer_id}/expire`: the existing lazy expiry
(`app/offers/service.expire_dispatched_offer` -> `_expire`) applied on
request to one overdue PENDING offer of a DISPATCHED job, plus the advisory
`expirable` flag."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import Select, and_, func, select

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.jobs.enums import JobStatus
from app.jobs.models import Job
from app.offers.models import JobOffer, OfferStatus
from app.offers.schemas import OfferResponse, RejectOfferRequest
from app.offers.service import (
    expire_dispatched_offer,
    operations_expiry_refusal,
    operations_rejection_refusal,
    reject_dispatched_offer,
)
from app.workers.dependencies import DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/dev/operations/offers", tags=["dev operations"])

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


class OperationsOfferResponse(OfferResponse):
    # PENDING and past `expires_at` (the existing lazy-expiry condition),
    # still stored as PENDING: the next existing write path expires it.
    due: bool
    worker_name: str
    worker_workforce_type: WorkforceType
    worker_active: bool
    # The offer's job, as it is now.
    job_status: JobStatus
    job_assigned_worker_id: str | None
    # Module 51: whether Operations may reject it now — the reject command's
    # own refusal rules (`operations_rejection_refusal`) on these same
    # facts. Advisory: the command re-checks everything at the write.
    rejectable: bool
    # Module 53: whether Operations may expire it now — the expire command's
    # own refusal rules (`operations_expiry_refusal`): `due`, and a
    # dispatched job still OFFERED. Advisory, like `rejectable`.
    expirable: bool


class OperationsOfferPage(BaseModel):
    items: list[OperationsOfferResponse]
    limit: int
    offset: int
    # Offers matching the filters, across all pages.
    total: int
    has_more: bool


def _rows(now: datetime) -> Select[tuple[JobOffer, Worker, str, str | None, bool]]:
    """One query: each offer with its worker and its job's status. `due`
    is evaluated in SQL with exactly the condition `_expire` uses."""
    due = and_(JobOffer.status == OfferStatus.PENDING.value, JobOffer.expires_at <= now)
    return (select(JobOffer, Worker, Job.status, Job.assigned_worker_id, due.label("due"))
            .join(Worker, Worker.id == JobOffer.worker_id)
            .join(Job, Job.id == JobOffer.job_id))


def _item(offer: JobOffer, worker: Worker, job_status: str, job_assigned: str | None,
          due: bool) -> OperationsOfferResponse:
    base = OfferResponse.from_offer(offer)
    refusal = operations_rejection_refusal(job_status, job_assigned, offer.status, offer.worker_id, bool(due))
    expiry_refusal = operations_expiry_refusal(job_status, job_assigned, offer.status, offer.worker_id, bool(due))
    return OperationsOfferResponse(
        **{name: getattr(base, name) for name in OfferResponse.model_fields}, due=bool(due),
        worker_name=worker.name, worker_workforce_type=WorkforceType(worker.workforce_type),
        worker_active=worker.active, job_status=JobStatus(job_status), job_assigned_worker_id=job_assigned,
        rejectable=refusal is None, expirable=expiry_refusal is None,
    )


Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Offset = Annotated[int, Query(ge=0)]
StatusFilter = Annotated[OfferStatus | None, Query()]
IdFilter = Annotated[str | None, Query(min_length=1, max_length=64)]


@router.get("", response_model=OperationsOfferPage)
def list_offers(_: OperationsActor, db: DbSession, now: Now, limit: Limit = DEFAULT_LIMIT, offset: Offset = 0,
                status: StatusFilter = None, job_id: IdFilter = None,
                worker_id: IdFilter = None) -> OperationsOfferPage:
    """Offers, newest first (`offered_at` DESC, then `id` DESC), filtered
    and paginated in the database. An unknown job / worker matches nothing.
    `status` filters the STORED status (a due offer is still `pending`)."""
    conditions = []
    if status is not None:
        conditions.append(JobOffer.status == status.value)
    if job_id is not None:
        conditions.append(JobOffer.job_id == job_id)
    if worker_id is not None:
        conditions.append(JobOffer.worker_id == worker_id)

    total = db.scalar(select(func.count()).select_from(JobOffer).where(*conditions)) or 0
    rows = db.execute(_rows(now).where(*conditions).order_by(JobOffer.offered_at.desc(), JobOffer.id.desc())
                      .limit(limit).offset(offset)).all()
    return OperationsOfferPage(items=[_item(*row) for row in rows], limit=limit, offset=offset, total=total,
                               has_more=offset + len(rows) < total)


@router.get("/{offer_id}", response_model=OperationsOfferResponse)
def get_offer(offer_id: str, _: OperationsActor, db: DbSession, now: Now) -> OperationsOfferResponse:
    """One offer; 404 `not_found` ("Offer not found.") if unknown."""
    return _read(db, offer_id, now)


def _read(db: DbSession, offer_id: str, now: datetime) -> OperationsOfferResponse:
    row = db.execute(_rows(now).where(JobOffer.id == offer_id)).one_or_none()
    if row is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Offer not found.")
    return _item(*row)


# --- Module 51: the one command ---------------------------------------------------------


@router.post("/{offer_id}/reject", response_model=OperationsOfferResponse)
def reject_offer(offer_id: str, body: RejectOfferRequest, actor: OperationsActor, db: DbSession,
                 now: Now) -> OperationsOfferResponse:
    """Operations reject a live PENDING offer of a DISPATCHED job with the
    worker rejection's own contract (`reason` required, 1–500 characters,
    422 if blank). 404 unknown offer; 409 (nothing written) if accepted,
    rejected, expired (stored or past `expires_at`), cancelled, pre-assigned
    or the job moved on. On success the job is READY_FOR_DISPATCH again,
    offered to nobody; returns the offer as now stored."""
    reject_dispatched_offer(db, offer_id, body.reason, actor.subject, now)
    db.flush()
    return _read(db, offer_id, now)


# --- Module 53: expire an overdue dispatched offer ---------------------------------------


@router.post("/{offer_id}/expire", response_model=OperationsOfferResponse)
def expire_offer(offer_id: str, actor: OperationsActor, db: DbSession, now: Now) -> OperationsOfferResponse:
    """Operations expire an overdue (`expires_at <= now`, server clock)
    PENDING offer of a DISPATCHED job with the existing expiry. No body. 404
    unknown offer; 409 (nothing written) if not yet overdue, accepted,
    rejected, expired, cancelled, pre-assigned or the job moved on. On
    success the offer is EXPIRED and the job READY_FOR_DISPATCH, offered to
    nobody; returns the offer as now stored."""
    expire_dispatched_offer(db, offer_id, actor.subject, now)
    db.flush()
    return _read(db, offer_id, now)
