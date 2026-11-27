"""T-M2b (contract S7, E-61 to E-65, E-67): live travel tracking only while `en_route`, the customer's share-trip links, the
public share page, the staff tracking read and the staff arrival override.

    POST   /worker/jobs/{id}/locations                       E-61  partner (assigned): points[] <= 20, only `en_route`
    GET    /customer/jobs/{id}/tracking                      E-62  customer (own)
    POST   /customer/jobs/{id}/share-links                   E-63  customer (own), only accepted / en_route
    DELETE /customer/jobs/{id}/share-links/{link_id}               revoke
    GET    /share/{token}                                    E-64  public, unguessable 128-bit token, every view logged
    GET    /operations/jobs/{id}/tracking                    E-65  IO, DH(D4), OC: E-62 plus the point history
    POST   /operations/jobs/{id}/arrival-override            E-67  IO, DH(D4), OC: arrived with a reason (not in the radius)"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from app.audit.service import record as audit
from app.auth.dependencies import CurrentWorker
from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import service as customers
from app.customers.identity import CurrentCustomer
from app.jobs.enums import JobStatus
from app.jobs.events import ActorType, JobActor
from app.jobs.models import Job
from app.jobs.transitions import compare_and_set, load_job, load_owned_job
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.tracking import service
from app.tracking.models import JobLocationPoint
from app.workers.dependencies import CurrentWorkerRecord, DbSession

worker_router = APIRouter(prefix="/worker/jobs", tags=["tracking"])
customer_router = APIRouter(prefix="/customer/jobs", tags=["tracking"])
operations_router = APIRouter(prefix="/operations/jobs", tags=["operations"])
public_router = APIRouter(tags=["tracking"])  # mounted at the root: `<PUBLIC_SHARE_BASE_URL>/share/<token>`

Lat = Annotated[float, Field(ge=-90, le=90)]
Lng = Annotated[float, Field(ge=-180, le=180)]


class PointBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: Lat
    lng: Lng
    accuracy_m: Annotated[float, Field(ge=0, le=100_000)] | None = None
    recorded_at: datetime


class PointsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points: Annotated[list[PointBody], Field(min_length=1, max_length=service.MAX_POINTS_PER_CALL)]


def _speed(request: Request) -> int:
    return int(request.app.state.settings.tracking_mock_speed_kmh)


@worker_router.post("/{job_id}/locations")
def post_locations(job_id: str, body: PointsBody, request: Request, identity: CurrentWorker, _: CurrentWorkerRecord,
                   db: DbSession, now: Now) -> dict[str, int]:
    s = request.app.state.settings
    job = load_owned_job(db, job_id, identity)
    stored = service.ingest(
        db, job, identity.worker_id,
        [service.RawPoint(p.lat, p.lng, p.accuracy_m, p.recorded_at if p.recorded_at.tzinfo else
                          p.recorded_at.replace(tzinfo=UTC)) for p in body.points], now,
        max_age_seconds=s.tracking_point_max_age_seconds, min_interval_seconds=s.tracking_min_interval_seconds)
    return {"accepted": stored}


@customer_router.get("/{job_id}/tracking")
def customer_tracking(job_id: str, request: Request, customer: CurrentCustomer, db: DbSession) -> dict[str, object]:
    return service.tracking_state(db, customers.owned_job(db, customer.id, job_id), _speed(request))


@customer_router.post("/{job_id}/share-links", status_code=201)
def create_share_link(job_id: str, request: Request, customer: CurrentCustomer, db: DbSession,
                      now: Now) -> dict[str, str]:
    job = customers.owned_job(db, customer.id, job_id)
    link, token = service.create_link(db, job, customer.id, now)
    base = request.app.state.settings.public_share_base_url.rstrip("/")
    return {"link_id": link.id, "url": f"{base}/share/{token}", "expires": "at_arrival"}


@customer_router.delete("/{job_id}/share-links/{link_id}", status_code=204)
def revoke_share_link(job_id: str, link_id: str, customer: CurrentCustomer, db: DbSession, now: Now) -> Response:
    service.revoke_link(db, customers.owned_job(db, customer.id, job_id), customer.id, link_id, now)
    return Response(status_code=204)


@public_router.get("/share/{token}")
def public_share(token: Annotated[str, Field(min_length=8, max_length=64)], request: Request, db: DbSession,
                 now: Now) -> dict[str, object]:
    return service.view_by_token(db, token, now, _speed(request))


# --- staff ------------------------------------------------------------------------------------------------------

TrackingActor = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH, R.OC))]


@operations_router.get("/{job_id}/tracking")
def operations_tracking(job_id: str, request: Request, actor: TrackingActor, db: DbSession) -> dict[str, object]:
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO, R.OC}))
    job = load_job(db, job_id)
    state = service.tracking_state(db, job, _speed(request))
    if state["status"] == "en_route":  # the point history only while the trip is active
        points = db.scalars(select(JobLocationPoint).where(JobLocationPoint.job_id == job.id)
                            .order_by(JobLocationPoint.recorded_at.desc()).limit(200)).all()
        state["points"] = [{"lat": p.latitude, "lng": p.longitude, "accuracy_m": p.accuracy_m,
                            "recorded_at": service._iso(p.recorded_at)} for p in reversed(points)]
    return state


OverrideReason = Literal["gps_unavailable", "location_inaccurate", "customer_confirmed_arrival",
                         "partner_on_site_verified", "other"]


class ArrivalOverrideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: OverrideReason
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


@operations_router.post("/{job_id}/arrival-override")
def arrival_override(job_id: str, body: ArrivalOverrideBody, actor: TrackingActor, db: DbSession,
                     now: Now) -> dict[str, Any]:
    """E-67: staff mark a partner who is `en_route` as `arrived` although the 150 m check did not pass, with a reason.
    422 `reason_required` (`other` needs a note); 409 `not_en_route`, `state_changed` (already arrived)."""
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO, R.OC}))
    if body.reason_code == "other" and not (body.note or "").strip():
        raise ApiError(ErrorCode.VALIDATION, "A note is required for the reason `other`.",
                       details={"reason": "reason_required"})
    job = load_job(db, job_id)
    if job.status == JobStatus.ARRIVED.value:
        raise ApiError(ErrorCode.CONFLICT, "The job has already arrived.", details={"reason": "state_changed"})
    if job.status != JobStatus.EN_ROUTE.value:
        raise ApiError(ErrorCode.CONFLICT, "The partner is not on the way.", details={"reason": "not_en_route"})
    distance = service.distance_to_job_m(service.latest_point(db, job.id), job)
    override = {"actor": actor.subject, "reason_code": body.reason_code, "note": body.note,
                "distance_m": round(distance, 1) if distance is not None else None}
    compare_and_set(db, job, expected=JobStatus.EN_ROUTE, target=JobStatus.ARRIVED, now=now,
                    actor=JobActor(ActorType.SYSTEM, actor.subject), extra={"arrived_at": now},
                    metadata={"arrival_override": override},
                    conflict_message="The job changed; refresh and check again.")
    audit(db, kind="job.arrival_override", actor=actor.subject, subject=f"job:{job_id}", now=now, roles=actor.roles,
          department=Department.D4.value, reason_code=body.reason_code, after={"distance_m": override["distance_m"]})
    return {"job_id": job_id, "status": JobStatus.ARRIVED.value, "arrival_override": override}
