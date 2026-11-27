from collections.abc import Sequence

from fastapi import APIRouter, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import CurrentWorker
from app.core.clock import Now
from app.jobs.models import Job
from app.offers import service
from app.offers.models import JobOffer, OfferStatus
from app.offers.schemas import OfferListResponse, OfferResponse, RejectOfferRequest
from app.workers.dependencies import CurrentWorkerRecord, DbSession

router = APIRouter(prefix="/worker/offers", tags=["offers"])


def _with_summaries(db: Session, offers: Sequence[JobOffer]) -> list[OfferResponse]:
    """Instant contract v1: each offer with its job's customer-safe
    `job_summary` (one query for all the offers' jobs). Ownership was
    already checked by the caller (the worker's own offers only)."""
    job_ids = {o.job_id for o in offers}
    jobs = {j.id: j for j in db.scalars(select(Job).where(Job.id.in_(job_ids)))} if job_ids else {}
    return [OfferResponse.from_offer(o, jobs.get(o.job_id)) for o in offers]


def _with_summary(db: Session, offer: JobOffer) -> OfferResponse:
    return _with_summaries(db, [offer])[0]


@router.get("", response_model=OfferListResponse)
def list_my_offers(worker: CurrentWorkerRecord, db: DbSession, now: Now,
                   status: OfferStatus | None = None) -> OfferListResponse:
    """The current worker's offers, newest first (optionally one status).
    Past-due PENDING offers are expired first, using the server clock."""
    offers = service.list_offers(db, worker.id, now, status)
    return OfferListResponse(items=_with_summaries(db, offers))


@router.get("/{offer_id}", response_model=OfferResponse)
def get_my_offer(offer_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                 now: Now) -> OfferResponse:
    return _with_summary(db, service.load_owned_offer(db, offer_id, identity, now))


@router.post("/{offer_id}/accept", response_model=OfferResponse)
def accept_my_offer(offer_id: str, identity: CurrentWorker, _: CurrentWorkerRecord, db: DbSession,
                    now: Now, request: Request) -> OfferResponse:
    """PENDING -> ACCEPTED and the job -> ACCEPTED, atomically."""
    buffer = service.conflict_buffer(getattr(request.app.state, "settings", None))  # S1-T2 follow-up
    return _with_summary(db, service.accept_offer(db, offer_id, identity, now, buffer=buffer))


@router.post("/{offer_id}/reject", response_model=OfferResponse)
def reject_my_offer(offer_id: str, body: RejectOfferRequest, identity: CurrentWorker,
                    _: CurrentWorkerRecord, db: DbSession, now: Now) -> OfferResponse:
    """PENDING -> REJECTED. `reason` (free text) is required unless a quick-pick `reason_code` other than `other` is
    sent (E-54, T-M2); 422 otherwise. The code is recorded on the offer's `offer_rejected` event; no penalty."""
    return _with_summary(db, service.reject_offer(db, offer_id, identity, body.stored_reason, now,
                                                  reason_code=body.reason_code))
