"""Service eligibility, server-side. The rule is the Worker App's
`MockServiceEligibilityRepository` rule, unchanged (Module 12):

  no skill record for the service          -> NOT_ELIGIBLE
  skill record exists but INACTIVE         -> INACTIVE
  skill ACTIVE, qualification missing or
  not APPROVED                             -> TRAINING_REQUIRED
  skill ACTIVE, qualification APPROVED     -> ELIGIBLE

It never looks at availability, capacity or workload — dispatch composes
those separately.

The skill/qualification writes below are operations-only (Module 27); no
worker route calls them. Completing training never approves a
qualification here — that bridge (assessment -> approval) is future scope.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.eligibility.catalog import SERVICES
from app.eligibility.models import SkillLevel, SkillStatus, TrainingStatus, WorkerQualification, WorkerSkill


class EligibilityStatus(StrEnum):
    """The app's `EligibilityStatus`, one-to-one."""

    ELIGIBLE = "eligible"
    NOT_ELIGIBLE = "not_eligible"
    TRAINING_REQUIRED = "training_required"
    INACTIVE = "inactive"


@dataclass(frozen=True)
class EligibilityResult:
    status: EligibilityStatus
    reason: str
    training_status: TrainingStatus | None = None
    skill_level: SkillLevel | None = None

    @property
    def is_eligible(self) -> bool:
        return self.status == EligibilityStatus.ELIGIBLE


def service_id_for(service_category: str) -> str:
    """The app's `ServiceReference.id` for a job's service category."""
    return service_category.strip().lower()


def eligibility_for(db: Session, worker_ids: Sequence[str], service_category: str) -> dict[str, EligibilityResult]:
    from app.eligibility.catalog import worker_service_for

    service_id = worker_service_for(service_category)  # T-I: a Bathroom Cleaning job needs the `cleaning` skill
    skills = {
        s.worker_id: s
        for s in db.scalars(select(WorkerSkill).where(
            WorkerSkill.worker_id.in_(worker_ids), WorkerSkill.service_id == service_id))
    }
    qualifications = {
        q.worker_id: q
        for q in db.scalars(select(WorkerQualification).where(
            WorkerQualification.worker_id.in_(worker_ids), WorkerQualification.service_id == service_id))
    }
    result = {}
    for worker_id in worker_ids:
        skill = skills.get(worker_id)
        qualification = qualifications.get(worker_id)
        training = TrainingStatus(qualification.status) if qualification else None
        level = SkillLevel(skill.level) if skill else None
        if skill is None:
            result[worker_id] = EligibilityResult(
                EligibilityStatus.NOT_ELIGIBLE, f"No {service_category} skill on file.")
        elif skill.status == SkillStatus.INACTIVE.value:
            result[worker_id] = EligibilityResult(
                EligibilityStatus.INACTIVE, f"{service_category} skill is currently inactive.", training, level)
        elif training != TrainingStatus.APPROVED:
            result[worker_id] = EligibilityResult(
                EligibilityStatus.TRAINING_REQUIRED,
                f"Training/qualification for {service_category} is not yet approved.", training, level)
        else:
            result[worker_id] = EligibilityResult(
                EligibilityStatus.ELIGIBLE, "Active skill and approved qualification on file.", training, level)
    return result


def worker_eligibility(db: Session, worker_id: str) -> dict[str, EligibilityResult]:
    """One worker's eligibility for every catalog service, by service id —
    including the ones they are not eligible for."""
    return {service_id: eligibility_for(db, [worker_id], name)[worker_id] for service_id, name in SERVICES.items()}


# --- Operations-only writes ---------------------------------------------------


def require_known_service(service_id: str) -> str:
    """404 for a service id outside the catalog (no new services here)."""
    if service_id not in SERVICES:
        raise ApiError(ErrorCode.NOT_FOUND, "Service not found.")
    return service_id


def set_skill(db: Session, worker_id: str, service_id: str, level: SkillLevel | None, status: SkillStatus | None,
              now: datetime) -> WorkerSkill:
    """Create/update the worker's skill for a service. Creating needs both
    a level and a status (422 otherwise); an update changes only what is
    given, so activate/deactivate is `status` alone."""
    skill = db.scalar(select(WorkerSkill).where(
        WorkerSkill.worker_id == worker_id, WorkerSkill.service_id == service_id))
    if skill is None:
        if level is None or status is None:
            raise ApiError(ErrorCode.VALIDATION, "A new skill needs both a level and a status.")
        skill = WorkerSkill(id=f"skill-{uuid4().hex}", worker_id=worker_id, service_id=service_id,
                            level=level.value, status=status.value, created_at=now, updated_at=now)
        db.add(skill)
    else:
        if level is not None:
            skill.level = level.value
        if status is not None:
            skill.status = status.value
        skill.updated_at = now
    db.flush()
    return skill


def set_qualification(db: Session, worker_id: str, service_id: str, status: TrainingStatus,
                      now: datetime) -> WorkerQualification:
    """Create/update the worker's qualification status for a service.
    APPROVED stamps `approved_at` with the server clock (keeping an earlier
    stamp on a repeat); any other status — a revocation included — clears
    it, so a stale approval can never linger."""
    qualification = db.scalar(select(WorkerQualification).where(
        WorkerQualification.worker_id == worker_id, WorkerQualification.service_id == service_id))
    approved = status == TrainingStatus.APPROVED
    if qualification is None:
        qualification = WorkerQualification(id=f"qual-{uuid4().hex}", worker_id=worker_id, service_id=service_id,
                                            status=status.value, approved_at=now if approved else None,
                                            created_at=now, updated_at=now)
        db.add(qualification)
    else:
        if not approved:
            qualification.approved_at = None
        elif qualification.status != TrainingStatus.APPROVED.value or qualification.approved_at is None:
            qualification.approved_at = now
        qualification.status = status.value
        qualification.updated_at = now
    db.flush()
    return qualification
