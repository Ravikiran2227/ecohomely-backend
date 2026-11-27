"""Training lifecycle (Module 28), using the Module 13 states only:

  operations assigns           -> NOT_STARTED
  worker starts                NOT_STARTED -> IN_PROGRESS
  worker updates progress      (IN_PROGRESS, 0-100)
  worker completes at 100%     IN_PROGRESS -> ASSESSMENT_REQUIRED
  operations assesses PASS     ASSESSMENT_REQUIRED -> APPROVED
                               (+ qualification APPROVED, same transaction)
  operations assesses FAIL     ASSESSMENT_REQUIRED -> RETRAINING_REQUIRED
  operations reassigns         RETRAINING_REQUIRED -> NOT_STARTED

Every backend course is assessed, so completion never rests at COMPLETED
and never touches the qualification. Only an operations PASS of a required
course approves a qualification, and only when every required course for
that service is APPROVED for the worker. A FAIL leaves the qualification exactly as it was
(no revocation rule is invented here; operations can revoke via Module 27).

Worker transitions that do not apply to the current state are 409, like
job actions; operations requests in the wrong state are 422.
"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.eligibility.models import TrainingStatus, WorkerQualification
from app.eligibility.service import set_qualification
from app.training.catalog import COURSES, required_courses_for
from app.training.models import AssessmentResult, TrainingAssessment, WorkerTrainingAssignment


def _conflict(message: str, assignment: WorkerTrainingAssignment) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"current_status": assignment.status})


def _invalid(message: str, assignment: WorkerTrainingAssignment) -> ApiError:
    return ApiError(ErrorCode.VALIDATION, message, details={"current_status": assignment.status})


def latest_assessment(db: Session, assignment_id: str) -> TrainingAssessment | None:
    return db.scalar(select(TrainingAssessment).where(TrainingAssessment.assignment_id == assignment_id)
                     .order_by(TrainingAssessment.assessed_at.desc(), TrainingAssessment.created_at.desc())
                     .limit(1))


# --- Worker ------------------------------------------------------------------------


def start(assignment: WorkerTrainingAssignment, now: datetime) -> None:
    if assignment.status != TrainingStatus.NOT_STARTED.value:
        raise _conflict("This training has already been started.", assignment)
    assignment.status, assignment.started_at, assignment.updated_at = TrainingStatus.IN_PROGRESS.value, now, now


def update_progress(assignment: WorkerTrainingAssignment, progress_percent: int, now: datetime) -> None:
    if assignment.status != TrainingStatus.IN_PROGRESS.value:
        raise _conflict("Training must be in progress to update its progress.", assignment)
    assignment.progress_percent, assignment.updated_at = progress_percent, now


def complete(assignment: WorkerTrainingAssignment, now: datetime) -> None:
    """Hands the training to assessment. Never touches the qualification."""
    if assignment.status != TrainingStatus.IN_PROGRESS.value:
        raise _conflict("Training must be in progress to complete it.", assignment)
    if assignment.progress_percent < 100:
        raise _conflict("Complete all required training content before finishing.", assignment)
    assignment.status = TrainingStatus.ASSESSMENT_REQUIRED.value
    assignment.completed_at = assignment.assessment_ready_at = assignment.updated_at = now


# --- Operations --------------------------------------------------------------------


def assign(db: Session, worker_id: str, course_id: str, now: datetime) -> WorkerTrainingAssignment:
    """New assignment (NOT_STARTED), or a retraining cycle: an assignment in
    RETRAINING_REQUIRED goes back to NOT_STARTED with progress reset. Any
    other existing assignment is 422 (one per worker+course)."""
    course = COURSES.get(course_id)
    if course is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Training course not found.")
    assignment = db.scalar(select(WorkerTrainingAssignment).where(
        WorkerTrainingAssignment.worker_id == worker_id, WorkerTrainingAssignment.course_id == course_id))
    if assignment is None:
        assignment = WorkerTrainingAssignment(
            id=f"training-{uuid4().hex}", worker_id=worker_id, course_id=course_id, service_id=course.service_id,
            status=TrainingStatus.NOT_STARTED.value, progress_percent=0, assigned_at=now,
            created_at=now, updated_at=now)
        db.add(assignment)
    elif assignment.status == TrainingStatus.RETRAINING_REQUIRED.value:
        assignment.status, assignment.progress_percent = TrainingStatus.NOT_STARTED.value, 0
        assignment.started_at = assignment.completed_at = assignment.assessment_ready_at = None
        assignment.assigned_at = assignment.updated_at = now
    else:
        raise _invalid("This course is already assigned; only retraining can be reassigned.", assignment)
    db.flush()
    return assignment


def record_assessment(db: Session, assignment: WorkerTrainingAssignment, result: AssessmentResult,
                      assessed_by: str, notes: str | None,
                      now: datetime) -> tuple[TrainingAssessment, WorkerQualification | None]:
    """One operations decision. Runs inside the request transaction, so the
    assessment row, the training status and (on PASS) the qualification
    commit together or not at all. Returns the service's qualification
    record when this PASS approved it, else None."""
    if assignment.status != TrainingStatus.ASSESSMENT_REQUIRED.value:
        raise _invalid("This training is not awaiting assessment.", assignment)
    assessment = TrainingAssessment(id=f"assess-{uuid4().hex}", assignment_id=assignment.id, result=result.value,
                                    assessed_by=assessed_by, assessed_at=now, notes=notes,
                                    created_at=now, updated_at=now)
    db.add(assessment)
    passed = result == AssessmentResult.PASS
    assignment.status = (TrainingStatus.APPROVED if passed else TrainingStatus.RETRAINING_REQUIRED).value
    assignment.updated_at = now
    db.flush()

    gating = COURSES[assignment.course_id].required
    if not passed or not gating or not _all_required_approved(db, assignment.worker_id, assignment.service_id):
        return assessment, None
    return assessment, set_qualification(db, assignment.worker_id, assignment.service_id, TrainingStatus.APPROVED, now)


def _all_required_approved(db: Session, worker_id: str, service_id: str) -> bool:
    required = required_courses_for(service_id)
    if not required:
        return False
    approved = set(db.scalars(select(WorkerTrainingAssignment.course_id).where(
        WorkerTrainingAssignment.worker_id == worker_id, WorkerTrainingAssignment.course_id.in_(required),
        WorkerTrainingAssignment.status == TrainingStatus.APPROVED.value)))
    return approved == set(required)
