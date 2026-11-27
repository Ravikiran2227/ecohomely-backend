"""T-M3 (contract E-90a/b/c, D4): two-way ratings.

    POST /customer/jobs/{id}/rating     E-90a  customer (own): {stars 1-5, tags[], comment?}
    GET  /customer/jobs/{id}/rating            own rating, the window and the allowed tags
    POST /worker/jobs/{id}/rating       E-90b  partner (assigned): the same body
    GET  /operations/jobs/{id}/ratings  E-90c  QR, IO, CS, DH, AU: both ratings and the partner's aggregate

201 created; 409 `rating_exists`, `rating_not_allowed` (the job is not completed), `rating_window_closed`; 422 `tag_invalid`.
Ratings have no automatic consequence."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.auth.dependencies import CurrentWorker
from app.auth.staff_roles import StaffActor, require_staff_role
from app.core.clock import Now
from app.customers import service as customers
from app.customers.identity import CurrentCustomer
from app.jobs.models import Job
from app.jobs.transitions import load_job, load_owned_job
from app.ratings import service
from app.ratings.models import JobRating
from app.staff.models import StaffRole as R
from app.workers.dependencies import CurrentWorkerRecord, DbSession

customer_router = APIRouter(prefix="/customer/jobs", tags=["ratings"])
worker_router = APIRouter(prefix="/worker/jobs", tags=["ratings"])
operations_router = APIRouter(prefix="/operations/jobs", tags=["operations"])


class RatingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stars: Annotated[int, Field(strict=True, ge=1, le=5)]
    tags: Annotated[list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]],
                    Field(max_length=5)] = []
    comment: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


def _iso(value: datetime | None) -> str | None:
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _view(r: JobRating) -> dict[str, Any]:
    return {"id": r.id, "job_id": r.job_id, "party": r.party, "stars": r.stars, "tags": r.tags or [],
            "comment": r.comment, "created_at": _iso(r.created_at)}


def _allowed_tags(request: Request) -> tuple[str, ...]:
    return request.app.state.settings.rating_tag_list


def _give(db: Any, request: Request, job: Job, party: str, rater_id: str, ratee_id: str | None, body: RatingBody,
          now: datetime) -> dict[str, Any]:
    s = request.app.state.settings
    return _view(service.give(db, job, party, rater_id, ratee_id, body.stars, body.tags, body.comment, now,
                              window_days=s.rating_window_days, allowed_tags=_allowed_tags(request)))


@customer_router.post("/{job_id}/rating", status_code=201)
def customer_rates(job_id: str, body: RatingBody, request: Request, customer: CurrentCustomer, db: DbSession,
                   now: Now) -> dict[str, Any]:
    job = customers.owned_job(db, customer.id, job_id)
    return _give(db, request, job, "customer", customer.id, job.assigned_worker_id, body, now)


@customer_router.get("/{job_id}/rating")
def customer_rating(job_id: str, request: Request, customer: CurrentCustomer, db: DbSession) -> dict[str, Any]:
    job = customers.owned_job(db, customer.id, job_id)
    mine = [r for r in service.for_job(db, job.id) if r.party == "customer"]
    closes = service.window_closes_at(db, job, request.app.state.settings.rating_window_days)
    return {"job_id": job.id, "rating": _view(mine[0]) if mine else None, "window_closes_at": _iso(closes),
            "allowed_tags": list(_allowed_tags(request))}


@worker_router.post("/{job_id}/rating", status_code=201)
def partner_rates(job_id: str, body: RatingBody, request: Request, identity: CurrentWorker, _: CurrentWorkerRecord,
                  db: DbSession, now: Now) -> dict[str, Any]:
    job = load_owned_job(db, job_id, identity)
    return _give(db, request, job, "partner", identity.worker_id, job.customer_id, body, now)


@worker_router.get("/{job_id}/rating")
def partner_rating(job_id: str, request: Request, identity: CurrentWorker, _: CurrentWorkerRecord,
                   db: DbSession) -> dict[str, Any]:
    job = load_owned_job(db, job_id, identity)
    mine = [r for r in service.for_job(db, job.id) if r.party == "partner"]
    closes = service.window_closes_at(db, job, request.app.state.settings.rating_window_days)
    return {"job_id": job.id, "rating": _view(mine[0]) if mine else None, "window_closes_at": _iso(closes),
            "allowed_tags": list(_allowed_tags(request))}


RatingReader = Annotated[StaffActor, Depends(require_staff_role(R.QR, R.IO, R.CS, R.DH, R.AU))]


@operations_router.get("/{job_id}/ratings")
def staff_ratings(job_id: str, actor: RatingReader, db: DbSession) -> dict[str, Any]:
    job = load_job(db, job_id)
    aggregate = (service.partner_aggregate(db, job.assigned_worker_id) if job.assigned_worker_id else
                 service.Aggregate(0, None))
    from app.stafftools.queues import moderation_of  # 0049 (CR-B5): the moderation state, staff view only

    ratings = service.for_job(db, job.id)
    states = moderation_of(db, [r.id for r in ratings])
    return {"job_id": job.id, "ratings": [{**_view(r), **states.get(r.id, {"moderation_state": "visible"})}
                                          for r in ratings],
            "partner_aggregate": {"worker_id": job.assigned_worker_id, "count": aggregate.count,
                                  "average": aggregate.average}}
