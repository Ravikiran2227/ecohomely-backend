"""Worker training (Module 28).

Worker routes act only on the session worker's own assignments (no worker
id in the path or body; another worker's assignment is 403). The worker can
start, record progress and complete — completion hands the training to
assessment and never approves anything. Assigning training and recording
assessment results are operations-only, through the dev-only routes below
(`dev-operations:<id>`; workers, customers and quality get 403).
"""

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dev_actors import OperationsActor
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.eligibility.models import TrainingStatus
from app.eligibility.router import QualificationResponse
from app.training import service
from app.training.models import AssessmentResult, TrainingAssessment, WorkerTrainingAssignment
from app.workers.dependencies import AnyStateWorkerRecord, DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/worker/training", tags=["training"])
dev_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class AssessmentSummary(BaseModel):
    """What the worker sees of the latest assessment (not who assessed)."""

    id: str
    result: AssessmentResult
    assessed_at: datetime
    notes: str | None

    @field_serializer("assessed_at")
    def _times(self, value: datetime) -> str | None:
        return _utc(value)


class AssignmentResponse(BaseModel):
    id: str
    worker_id: str
    course_id: str
    service_id: str
    status: TrainingStatus
    progress_percent: int
    # Every backend course is assessed before approval.
    assessment_required: bool = True
    assigned_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    assessment_ready_at: datetime | None
    updated_at: datetime
    latest_assessment: AssessmentSummary | None

    @field_serializer("assigned_at", "started_at", "completed_at", "assessment_ready_at", "updated_at")
    def _times(self, value: datetime | None) -> str | None:
        return _utc(value)

    @classmethod
    def of(cls, db: Session, row: WorkerTrainingAssignment) -> "AssignmentResponse":
        latest = service.latest_assessment(db, row.id)
        return cls(
            id=row.id, worker_id=row.worker_id, course_id=row.course_id, service_id=row.service_id,
            status=TrainingStatus(row.status), progress_percent=row.progress_percent, assigned_at=row.assigned_at,
            started_at=row.started_at, completed_at=row.completed_at, assessment_ready_at=row.assessment_ready_at,
            updated_at=row.updated_at,
            latest_assessment=AssessmentSummary(id=latest.id, result=AssessmentResult(latest.result),
                                                assessed_at=latest.assessed_at, notes=latest.notes)
            if latest else None,
        )


class AssignmentListResponse(BaseModel):
    items: list[AssignmentResponse]


class ProgressUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    progress_percent: int = Field(ge=0, le=100)


def _own(db: DbSession, worker: Worker, assignment_id: str) -> WorkerTrainingAssignment:
    assignment = db.get(WorkerTrainingAssignment, assignment_id)
    if assignment is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Training assignment not found.")
    if assignment.worker_id != worker.id:
        raise ApiError(ErrorCode.FORBIDDEN, "This resource belongs to another worker.")
    return assignment


# --- Worker --------------------------------------------------------------------------


@router.get("", response_model=AssignmentListResponse)
def list_my_training(worker: AnyStateWorkerRecord, db: DbSession) -> AssignmentListResponse:
    rows = db.scalars(select(WorkerTrainingAssignment).where(WorkerTrainingAssignment.worker_id == worker.id)
                      .order_by(WorkerTrainingAssignment.assigned_at, WorkerTrainingAssignment.id))
    return AssignmentListResponse(items=[AssignmentResponse.of(db, r) for r in rows])


@router.get("/{assignment_id}", response_model=AssignmentResponse)
def get_my_training(assignment_id: str, worker: AnyStateWorkerRecord, db: DbSession) -> AssignmentResponse:
    return AssignmentResponse.of(db, _own(db, worker, assignment_id))


@router.post("/{assignment_id}/start", response_model=AssignmentResponse)
def start_training(assignment_id: str, worker: AnyStateWorkerRecord, db: DbSession, now: Now) -> AssignmentResponse:
    assignment = _own(db, worker, assignment_id)
    service.start(assignment, now)
    db.flush()
    return AssignmentResponse.of(db, assignment)


@router.put("/{assignment_id}/progress", response_model=AssignmentResponse)
def update_training_progress(assignment_id: str, body: ProgressUpdate, worker: AnyStateWorkerRecord, db: DbSession,
                             now: Now) -> AssignmentResponse:
    assignment = _own(db, worker, assignment_id)
    service.update_progress(assignment, body.progress_percent, now)
    db.flush()
    return AssignmentResponse.of(db, assignment)


@router.post("/{assignment_id}/complete", response_model=AssignmentResponse)
def complete_training(assignment_id: str, worker: AnyStateWorkerRecord, db: DbSession,
                      now: Now) -> AssignmentResponse:
    """-> ASSESSMENT_REQUIRED. The qualification is not touched."""
    assignment = _own(db, worker, assignment_id)
    service.complete(assignment, now)
    db.flush()
    return AssignmentResponse.of(db, assignment)


# --- DEV/OPERATIONS ONLY -------------------------------------------------------------


class AssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    course_id: str = Field(min_length=1, max_length=100)


class AssessmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: AssessmentResult
    notes: str | None = Field(default=None, max_length=1000)


class AssessmentRecord(AssessmentSummary):
    assignment_id: str
    assessed_by: str

    @classmethod
    def of(cls, row: TrainingAssessment) -> "AssessmentRecord":
        return cls(id=row.id, assignment_id=row.assignment_id, result=AssessmentResult(row.result),
                   assessed_by=row.assessed_by, assessed_at=row.assessed_at, notes=row.notes)


class AssessmentResultResponse(BaseModel):
    assignment: AssignmentResponse
    assessment: AssessmentRecord
    # The service's qualification when this PASS approved it; else null.
    qualification: QualificationResponse | None


@dev_router.post("/workers/{worker_id}/training", response_model=AssignmentResponse)
def assign_training(worker_id: str, body: AssignRequest, _: OperationsActor, db: DbSession,
                    now: Now) -> AssignmentResponse:
    """Assign a course, or reassign one in RETRAINING_REQUIRED."""
    if db.get(Worker, worker_id) is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    return AssignmentResponse.of(db, service.assign(db, worker_id, body.course_id, now))


@dev_router.post("/training/{assignment_id}/assessment", response_model=AssessmentResultResponse)
def record_assessment(assignment_id: str, body: AssessmentRequest, actor: OperationsActor, db: DbSession,
                      now: Now) -> AssessmentResultResponse:
    """PASS -> training APPROVED (+ qualification APPROVED); FAIL ->
    RETRAINING_REQUIRED. One transaction."""
    assignment = db.get(WorkerTrainingAssignment, assignment_id)
    if assignment is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Training assignment not found.")
    notes = body.notes.strip() or None if body.notes else None
    assessment, qualification = service.record_assessment(db, assignment, body.result, actor.subject, notes, now)
    return AssessmentResultResponse(
        assignment=AssignmentResponse.of(db, assignment), assessment=AssessmentRecord.of(assessment),
        qualification=QualificationResponse.of(qualification) if qualification else None,
    )
