"""Worker skills, qualifications and eligibility (Module 27).

Worker routes are read-only and act only on the session worker (no worker
id in the path or body): a worker can never grant, activate or approve
anything for themselves. Skill and qualification state is written only by
operations, through the dev-only routes below (mounted only with dev auth,
`dev-operations:<id>` tokens; workers, customers and quality get 403).
Eligibility is always derived from the stored records, never stored.
"""

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, field_serializer
from sqlalchemy import select

from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.eligibility.catalog import service_name
from app.eligibility.models import SkillLevel, SkillStatus, TrainingStatus, WorkerQualification, WorkerSkill
from app.eligibility.service import (
    EligibilityResult,
    EligibilityStatus,
    require_known_service,
    set_qualification,
    set_skill,
    worker_eligibility,
)
from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/worker", tags=["eligibility"])
dev_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class SkillResponse(BaseModel):
    id: str
    worker_id: str
    service_id: str
    service_name: str
    level: SkillLevel
    status: SkillStatus
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _times(self, value: datetime) -> str | None:
        return _utc(value)

    @classmethod
    def of(cls, row: WorkerSkill) -> "SkillResponse":
        return cls(id=row.id, worker_id=row.worker_id, service_id=row.service_id,
                   service_name=service_name(row.service_id), level=SkillLevel(row.level),
                   status=SkillStatus(row.status), created_at=row.created_at, updated_at=row.updated_at)


class QualificationResponse(BaseModel):
    id: str
    worker_id: str
    service_id: str
    status: TrainingStatus
    approved_at: datetime | None
    updated_at: datetime

    @field_serializer("approved_at", "updated_at")
    def _times(self, value: datetime | None) -> str | None:
        return _utc(value)

    @classmethod
    def of(cls, row: WorkerQualification) -> "QualificationResponse":
        return cls(id=row.id, worker_id=row.worker_id, service_id=row.service_id,
                   status=TrainingStatus(row.status), approved_at=row.approved_at, updated_at=row.updated_at)


class EligibilityResponse(BaseModel):
    worker_id: str
    service_id: str
    service_name: str
    status: EligibilityStatus
    reason: str
    skill_level: SkillLevel | None
    qualification_status: TrainingStatus | None

    @classmethod
    def of(cls, worker_id: str, service_id: str, result: EligibilityResult) -> "EligibilityResponse":
        return cls(worker_id=worker_id, service_id=service_id, service_name=service_name(service_id),
                   status=result.status, reason=result.reason, skill_level=result.skill_level,
                   qualification_status=result.training_status)


class SkillListResponse(BaseModel):
    items: list[SkillResponse]


class QualificationListResponse(BaseModel):
    items: list[QualificationResponse]


class EligibilityListResponse(BaseModel):
    items: list[EligibilityResponse]


# --- Worker (read-only, session worker only) ------------------------------------


@router.get("/skills", response_model=SkillListResponse)
def get_my_skills(worker: CurrentWorkerRecord, db: DbSession) -> SkillListResponse:
    rows = db.scalars(select(WorkerSkill).where(WorkerSkill.worker_id == worker.id).order_by(WorkerSkill.service_id))
    return SkillListResponse(items=[SkillResponse.of(r) for r in rows])


@router.get("/qualifications", response_model=QualificationListResponse)
def get_my_qualifications(worker: CurrentWorkerRecord, db: DbSession) -> QualificationListResponse:
    rows = db.scalars(select(WorkerQualification).where(WorkerQualification.worker_id == worker.id)
                      .order_by(WorkerQualification.service_id))
    return QualificationListResponse(items=[QualificationResponse.of(r) for r in rows])


@router.get("/eligibility", response_model=EligibilityListResponse)
def get_my_eligibility(worker: CurrentWorkerRecord, db: DbSession) -> EligibilityListResponse:
    """Every catalog service, including the ones the worker is not eligible for."""
    return EligibilityListResponse(items=[EligibilityResponse.of(worker.id, service_id, result)
                                          for service_id, result in worker_eligibility(db, worker.id).items()])


@router.get("/eligibility/{service_id}", response_model=EligibilityResponse)
def get_my_service_eligibility(service_id: str, worker: CurrentWorkerRecord, db: DbSession) -> EligibilityResponse:
    require_known_service(service_id)
    return EligibilityResponse.of(worker.id, service_id, worker_eligibility(db, worker.id)[service_id])


# --- DEV/OPERATIONS ONLY --------------------------------------------------------


class SkillUpdate(BaseModel):
    """Creating needs both fields; an update may send either (status alone
    activates/deactivates)."""

    model_config = ConfigDict(extra="forbid")

    level: SkillLevel | None = None
    status: SkillStatus | None = None


class QualificationUpdate(BaseModel):
    """APPROVED approves; any other status (on an approved record) revokes."""

    model_config = ConfigDict(extra="forbid")

    status: TrainingStatus


def _known_worker(db: DbSession, worker_id: str) -> Worker:
    worker = db.get(Worker, worker_id)
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    return worker


@dev_router.put("/workers/{worker_id}/skills/{service_id}", response_model=SkillResponse)
def put_worker_skill(worker_id: str, service_id: str, body: SkillUpdate, _: OperationsActor, db: DbSession,
                     now: Now) -> SkillResponse:
    _known_worker(db, worker_id)
    require_known_service(service_id)
    if body.level is None and body.status is None:
        raise ApiError(ErrorCode.VALIDATION, "Nothing to update: send a level and/or a status.")
    return SkillResponse.of(set_skill(db, worker_id, service_id, body.level, body.status, now))


@dev_router.put("/workers/{worker_id}/qualifications/{service_id}", response_model=QualificationResponse)
def put_worker_qualification(worker_id: str, service_id: str, body: QualificationUpdate, _: OperationsActor,
                             db: DbSession, now: Now) -> QualificationResponse:
    _known_worker(db, worker_id)
    require_known_service(service_id)
    return QualificationResponse.of(set_qualification(db, worker_id, service_id, body.status, now))
