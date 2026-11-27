"""Phase 2: Operations link a worker to the Firebase identity they sign in with.

    GET    /operations/workers/{worker_id}/identity
    PUT    /operations/workers/{worker_id}/identity   {"firebase_uid": "<uid>"}
    DELETE /operations/workers/{worker_id}/identity

(and the same under `/dev/operations/...` with dev auth). The ONLY way a
production worker sign-in becomes a worker: an Operations user states which
Firebase UID is this worker (found in the Firebase console). The backend never
links by phone number and never lets the worker choose. A UID links to at most
one worker and a worker to at most one UID; changing a link is an explicit
unlink + link. Operations-only: workers, customers and quality reviewers are
refused.

Operations workforce reads (Owner-approved; read-only, SELECTs only):

    GET /operations/workers                 the worker list (bounded, paginated)
    GET /operations/workers/{worker_id}     one worker's setup, in one read
    GET /operations/catalog                 services, courses and the setup vocabularies

The worker list never carries the phone number or the Firebase UID (the
identity route is the only Operations read of the UID); it says only whether
a sign-in is linked. The per-worker read reuses the response models of the
worker routes (`/worker/availability`, `/worker/capacity`, `/worker/skills`,
`/worker/qualifications`, `/worker/training`, `/worker/territories`).
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Body, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.availability.models import AvailabilityStatus, WorkerAvailability
from app.availability.router import AvailabilityResponse, CapacityResponse, _capacity
from app.availability.service import MAX_CAPACITY_LIMIT
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.eligibility.catalog import SERVICES
from app.eligibility.models import SkillLevel, SkillStatus, TrainingStatus, WorkerQualification, WorkerSkill
from app.eligibility.router import QualificationResponse, SkillResponse
from app.territories.router import WorkerTerritoryResponse
from app.territories.service import worker_territories
from app.training.catalog import COURSES
from app.training.models import WorkerTrainingAssignment
from app.training.router import AssignmentResponse
from app.workers.dependencies import DbSession
from app.workers.models import WORKER_AUTH_PROVIDER_FIREBASE, Worker

logger = logging.getLogger(__name__)

dev_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])

IDENTITY_IN_USE = "identity_in_use"
WORKER_ALREADY_LINKED = "worker_already_linked"


class WorkerIdentityLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A Firebase UID: 1-128 characters, no whitespace.
    firebase_uid: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class WorkerIdentityResponse(BaseModel):
    worker_id: str
    linked: bool
    auth_provider: str | None
    firebase_uid: str | None

    @classmethod
    def of(cls, worker: Worker) -> "WorkerIdentityResponse":
        return cls(worker_id=worker.id, linked=worker.auth_subject is not None, auth_provider=worker.auth_provider,
                   firebase_uid=worker.auth_subject)


def _worker(db: DbSession, worker_id: str) -> Worker:
    worker = db.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    return worker


@dev_router.get("/workers/{worker_id}/identity", response_model=WorkerIdentityResponse)
def get_worker_identity(worker_id: str, _: OperationsActor, db: DbSession) -> WorkerIdentityResponse:
    return WorkerIdentityResponse.of(_worker(db, worker_id))


@dev_router.put("/workers/{worker_id}/identity", response_model=WorkerIdentityResponse)
def link_worker_identity(worker_id: str, body: Annotated[WorkerIdentityLink, Body()], actor: OperationsActor,
                         db: DbSession) -> WorkerIdentityResponse:
    """200: linked (or already linked to this same UID: nothing written).
    404 unknown worker. 409 (nothing written): the UID is linked to another
    worker (`identity_in_use`), or this worker is linked to a different UID
    (`worker_already_linked` — unlink first). 422 invalid body."""
    worker = _worker(db, worker_id)
    if worker.auth_subject == body.firebase_uid and worker.auth_provider == WORKER_AUTH_PROVIDER_FIREBASE:
        return WorkerIdentityResponse.of(worker)
    if worker.auth_subject is not None:
        raise ApiError(ErrorCode.CONFLICT, "This worker is already linked to another sign-in. Unlink it first.",
                       details={"reason": WORKER_ALREADY_LINKED})
    other = db.scalar(select(Worker.id).where(Worker.auth_provider == WORKER_AUTH_PROVIDER_FIREBASE,
                                              Worker.auth_subject == body.firebase_uid))
    if other is not None:
        raise ApiError(ErrorCode.CONFLICT, "This sign-in is already linked to another worker.",
                       details={"reason": IDENTITY_IN_USE})
    try:
        with db.begin_nested():  # the partial unique index is the final boundary against a concurrent link
            worker.auth_provider, worker.auth_subject = WORKER_AUTH_PROVIDER_FIREBASE, body.firebase_uid
            db.flush()
    except IntegrityError:
        raise ApiError(ErrorCode.CONFLICT, "This sign-in is already linked to another worker.",
                       details={"reason": IDENTITY_IN_USE}) from None
    logger.info("Worker identity linked: worker=%s by operator=%s", worker.id, actor.subject)
    return WorkerIdentityResponse.of(worker)


@dev_router.delete("/workers/{worker_id}/identity", response_model=WorkerIdentityResponse)
def unlink_worker_identity(worker_id: str, actor: OperationsActor, db: DbSession) -> WorkerIdentityResponse:
    """200: unlinked (or was not linked). 404 unknown worker. The worker can
    no longer sign in until linked again."""
    worker = _worker(db, worker_id)
    if worker.auth_subject is not None:
        worker.auth_provider, worker.auth_subject = None, None
        db.flush()
        logger.info("Worker identity unlinked: worker=%s by operator=%s", worker.id, actor.subject)
    return WorkerIdentityResponse.of(worker)


# --- Operations workforce reads --------------------------------------------------------------------------

DEFAULT_WORKER_LIMIT = 50
MAX_WORKER_LIMIT = 100


class OperationsWorkerSummary(BaseModel):
    id: str
    name: str
    workforce_type: WorkforceType
    service_category: str
    active: bool
    # null: the worker has never set an availability status.
    availability_status: AvailabilityStatus | None
    # Whether a Firebase sign-in is linked (the UID itself: the identity route).
    identity_linked: bool

    @classmethod
    def of(cls, worker: Worker, availability: str | None) -> "OperationsWorkerSummary":
        return cls(id=worker.id, name=worker.name, workforce_type=WorkforceType(worker.workforce_type),
                   service_category=worker.service_category, active=worker.active,
                   availability_status=AvailabilityStatus(availability) if availability else None,
                   identity_linked=worker.auth_subject is not None)


class OperationsWorkerPage(BaseModel):
    items: list[OperationsWorkerSummary]
    limit: int
    offset: int
    # Workers matching the filters, across all pages.
    total: int
    has_more: bool


class OperationsWorkerDetail(BaseModel):
    """One worker's setup. Each part is the worker route's own representation."""

    worker: OperationsWorkerSummary
    availability: AvailabilityResponse
    capacity: CapacityResponse
    skills: list[SkillResponse]
    qualifications: list[QualificationResponse]
    training: list[AssignmentResponse]
    territories: list[WorkerTerritoryResponse]


WorkerLimit = Annotated[int, Query(ge=1, le=MAX_WORKER_LIMIT)]
WorkerOffset = Annotated[int, Query(ge=0)]
ActiveFilter = Annotated[bool | None, Query()]
SearchFilter = Annotated[str | None, Query(min_length=1, max_length=200)]


@dev_router.get("/workers", response_model=OperationsWorkerPage)
def list_workers(_: OperationsActor, db: DbSession, limit: WorkerLimit = DEFAULT_WORKER_LIMIT,
                 offset: WorkerOffset = 0, active: ActiveFilter = None,
                 q: SearchFilter = None) -> OperationsWorkerPage:
    """Workers by id. `active` filters on the worker record; `q` matches a
    case-insensitive substring of the id or the name (the phone number is
    never searched)."""
    conditions = []
    if active is not None:
        conditions.append(Worker.active.is_(active))
    if q is not None and q.strip():
        term = q.strip()
        conditions.append(or_(Worker.id.icontains(term, autoescape=True),
                              Worker.name.icontains(term, autoescape=True)))
    total = db.scalar(select(func.count()).select_from(Worker).where(*conditions)) or 0
    rows = db.execute(
        select(Worker, WorkerAvailability.status)
        .outerjoin(WorkerAvailability, WorkerAvailability.worker_id == Worker.id)
        .where(*conditions).order_by(Worker.id).limit(limit).offset(offset)).tuples().all()
    return OperationsWorkerPage(items=[OperationsWorkerSummary.of(w, status) for w, status in rows], limit=limit,
                                offset=offset, total=total, has_more=offset + len(rows) < total)


@dev_router.get("/workers/{worker_id}", response_model=OperationsWorkerDetail)
def get_worker(worker_id: str, _: OperationsActor, db: DbSession, now: Now) -> OperationsWorkerDetail:
    """404 `not_found` ("Worker not found.") for an unknown worker. An
    inactive worker is returned (`worker.active: false`)."""
    worker = db.get(Worker, worker_id)
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    availability = db.get(WorkerAvailability, worker.id)
    skills = db.scalars(select(WorkerSkill).where(WorkerSkill.worker_id == worker.id)
                        .order_by(WorkerSkill.service_id))
    qualifications = db.scalars(select(WorkerQualification).where(WorkerQualification.worker_id == worker.id)
                                .order_by(WorkerQualification.service_id))
    training = db.scalars(select(WorkerTrainingAssignment).where(WorkerTrainingAssignment.worker_id == worker.id)
                          .order_by(WorkerTrainingAssignment.assigned_at, WorkerTrainingAssignment.id))
    return OperationsWorkerDetail(
        worker=OperationsWorkerSummary.of(worker, availability.status if availability else None),
        availability=AvailabilityResponse.of(worker, availability, now),
        capacity=_capacity(db, worker, now),
        skills=[SkillResponse.of(r) for r in skills],
        qualifications=[QualificationResponse.of(r) for r in qualifications],
        training=[AssignmentResponse.of(db, r) for r in training],
        territories=[WorkerTerritoryResponse.of(row, territory)
                     for row, territory in worker_territories(db, worker.id)],
    )


class CatalogService(BaseModel):
    id: str
    name: str


class CatalogCourse(BaseModel):
    id: str
    service_id: str
    required: bool


class OperationsCatalogResponse(BaseModel):
    """Read from the backend modules on every call; nothing is copied here.
    `services`: `app/eligibility/catalog.SERVICES` (package-only services are
    not in it); `courses`: `app/training/catalog.COURSES`; both in source order."""

    services: list[CatalogService]
    courses: list[CatalogCourse]
    skill_levels: list[SkillLevel]
    skill_statuses: list[SkillStatus]
    training_statuses: list[TrainingStatus]
    availability_statuses: list[AvailabilityStatus]
    workforce_types: list[WorkforceType]
    max_capacity_limit: int


@dev_router.get("/catalog", response_model=OperationsCatalogResponse)
def get_catalog(_: OperationsActor) -> OperationsCatalogResponse:
    return OperationsCatalogResponse(
        services=[CatalogService(id=service_id, name=name) for service_id, name in SERVICES.items()],
        courses=[CatalogCourse(id=course_id, service_id=c.service_id, required=c.required)
                 for course_id, c in COURSES.items()],
        skill_levels=list(SkillLevel), skill_statuses=list(SkillStatus), training_statuses=list(TrainingStatus),
        availability_statuses=list(AvailabilityStatus), workforce_types=list(WorkforceType),
        max_capacity_limit=MAX_CAPACITY_LIMIT,
    )
