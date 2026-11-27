"""Completion flow (Module 23), backend-authoritative:

IN_PROGRESS -> CHECKLIST_COMPLETED          worker submits the checklist
            -> EVIDENCE_SUBMITTED           worker submits before/after evidence;
                                            a PENDING customer confirmation opens
            -> CUSTOMER_CONFIRMATION        customer confirms (declining leaves the
            -> QUALITY_REVIEW               job EVIDENCE_SUBMITTED); entering review
                                            is the automatic system step that follows,
                                            in the same transaction, with a PENDING review
            -> COMPLETED | RE_CLEAN_REQUIRED  quality reviewer passes / fails (with a
                                            reason, raising a linked quality issue)

Each operation is one transaction: status writes are compare-and-set and
the confirmation/review rows are updated compare-and-set too, so a stale or
concurrent request is a 409 and nothing it wrote survives (the request
session rolls back on any error).
"""

from collections import Counter
from datetime import datetime
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth.identity import AuthenticatedWorker
from app.core.errors import ApiError, ErrorCode
from app.jobs.checklist_catalog import template_for_job
from app.jobs.completion_models import (
    CustomerConfirmation, JobChecklistItem, JobEvidence, QualityIssue, QualityReview,
)
from app.jobs.completion_schemas import ChecklistSubmission, EvidenceSubmission
from app.jobs.enums import (
    CustomerConfirmationStatus, EvidenceType, JobStatus, QualityIssueStatus, QualityIssueType,
    QualityReviewStatus,
)
from app.jobs.events import CUSTOMER, SYSTEM, JobActor, JobEventType, record_job_event
from app.jobs.models import Job
from app.jobs.transitions import check_path, compare_and_set, transition_job
from app.evidence import service as evidence_service
from app.evidence.models import EvidenceUpload
from app.evidence.verifier import upload_reference
from app.reclean.chain import after_quality_decision
from app.reclean.evidence import EvidenceVerifier, NoEvidenceStore, require_verifiable_evidence

REQUIRED_EVIDENCE = (EvidenceType.BEFORE, EvidenceType.AFTER)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


# --- Reads -----------------------------------------------------------------


def checklist_rows(db: Session, job_id: str) -> list[JobChecklistItem]:
    return list(db.scalars(
        select(JobChecklistItem).where(JobChecklistItem.job_id == job_id).order_by(JobChecklistItem.position)
    ).all())


def evidence_rows(db: Session, job_id: str) -> list[JobEvidence]:
    return list(db.scalars(
        select(JobEvidence).where(JobEvidence.job_id == job_id).order_by(JobEvidence.captured_at, JobEvidence.id)
    ).all())


def confirmation_for(db: Session, job_id: str) -> CustomerConfirmation | None:
    return db.scalar(select(CustomerConfirmation).where(CustomerConfirmation.job_id == job_id))


def review_for(db: Session, job_id: str) -> QualityReview | None:
    return db.scalar(select(QualityReview).where(QualityReview.job_id == job_id))


def issues_for(db: Session, job_id: str) -> list[QualityIssue]:
    return list(db.scalars(
        select(QualityIssue).where(QualityIssue.job_id == job_id).order_by(QualityIssue.created_at, QualityIssue.id)
    ).all())


# --- Worker: checklist -----------------------------------------------------


def submit_checklist(
    db: Session, job_id: str, worker: AuthenticatedWorker, body: ChecklistSubmission, now: datetime
) -> tuple[Job, list[JobChecklistItem]]:
    """IN_PROGRESS -> CHECKLIST_COMPLETED. The server's catalog for the
    job's service decides which items exist and which are required; every
    required item must be submitted as completed (422 otherwise)."""
    submitted = {item.item_id: item for item in body.items}

    def validate(job: Job) -> dict[str, object]:
        template = template_for_job(job)
        known = {item.id for item in template}
        problems: dict[str, list[str]] = {}
        duplicates = sorted(k for k, n in Counter(i.item_id for i in body.items).items() if n > 1)
        if duplicates:
            problems["duplicate_items"] = duplicates
        unknown = sorted(set(submitted) - known)
        if unknown:
            problems["unknown_items"] = unknown
        incomplete = [t.id for t in template
                      if t.is_required and not (t.id in submitted and submitted[t.id].completed)]
        if incomplete:
            problems["incomplete_required_items"] = incomplete
        if problems:
            raise ApiError(ErrorCode.VALIDATION, "Complete all required checklist items.", details=problems)
        return {"checklist_completed_at": now}

    job = transition_job(db, job_id=job_id, worker=worker, target=JobStatus.CHECKLIST_COMPLETED,
                         now=now, validate=validate,
                         metadata={"completed_items": sorted(i for i, e in submitted.items() if e.completed)})
    rows = []
    for position, item in enumerate(template_for_job(job)):
        entry = submitted.get(item.id)
        completed = bool(entry and entry.completed)
        rows.append(JobChecklistItem(
            job_id=job.id, item_id=item.id, position=position, title=item.title,
            instruction=item.instruction, is_required=item.is_required, is_completed=completed,
            completed_at=now if completed else None, notes=entry.notes if entry else None,
        ))
    db.add_all(rows)
    db.flush()
    return job, rows


# --- Worker: evidence ------------------------------------------------------


def submit_evidence(
    db: Session, job_id: str, worker: AuthenticatedWorker, body: EvidenceSubmission, now: datetime,
    *, require_stored_evidence: bool = False,
) -> tuple[Job, list[JobEvidence]]:
    """CHECKLIST_COMPLETED -> EVIDENCE_SUBMITTED. Needs at least one
    `before` and one `after` item (422 otherwise) and a stored checklist
    with every required item completed (409 otherwise). Opens the job's
    PENDING customer confirmation.

    Phase 2.5B: an item is either a legacy `reference` or an `upload_id` of
    a server-verified upload of this job and worker (422
    `invalid_evidence_upload` otherwise); a linked item's reference is
    `evidence:<upload id>` and its time the upload's verification time.
    With `require_stored_evidence` (EVIDENCE_STORAGE_REQUIRED, U7) every
    item must be an upload (422 `placeholder_evidence_not_accepted`)."""
    upload_items = [(item.upload_id, item.type.value) for item in body.items if item.upload_id is not None]
    uploads: dict[str, EvidenceUpload] = {}

    def validate(job: Job) -> dict[str, object]:
        nonlocal uploads
        stored = checklist_rows(db, job.id)
        if not stored or any(r.is_required and not r.is_completed for r in stored):
            raise ApiError(ErrorCode.CONFLICT, "The job's checklist is not complete.")
        present = {item.type for item in body.items}
        missing = [t.value for t in REQUIRED_EVIDENCE if t not in present]
        if missing:
            raise ApiError(ErrorCode.VALIDATION, "Add both before and after evidence.",
                           details={"missing_evidence": missing})
        if require_stored_evidence and len(upload_items) != len(body.items):
            raise ApiError(ErrorCode.VALIDATION, "Every evidence item must be an uploaded photo.",
                           details={"reason": "placeholder_evidence_not_accepted"})
        if confirmation_for(db, job.id) is not None:
            raise ApiError(ErrorCode.CONFLICT, "A customer confirmation already exists for this job.")
        if upload_items:
            uploads = evidence_service.uploads_for_submission(db, job, worker.worker_id, upload_items)
        return {"evidence_submitted_at": now}

    job = transition_job(db, job_id=job_id, worker=worker, target=JobStatus.EVIDENCE_SUBMITTED,
                         now=now, validate=validate,
                         metadata={"evidence_count": len(body.items),
                                   "evidence_types": sorted({i.type.value for i in body.items})})
    rows = []
    for item in body.items:
        if item.upload_id is not None:
            upload = uploads[item.upload_id]
            rows.append(JobEvidence(id=_new_id("evd"), job_id=job.id, worker_id=worker.worker_id,
                                    evidence_type=item.type.value, reference=upload_reference(upload.id),
                                    evidence_upload_id=upload.id, captured_at=upload.verified_at or now,
                                    note=item.note))
        else:
            rows.append(JobEvidence(id=_new_id("evd"), job_id=job.id, worker_id=worker.worker_id,
                                    evidence_type=item.type.value, reference=item.reference or "",
                                    captured_at=item.captured_at or now, note=item.note))
    db.add_all(rows)
    db.add(CustomerConfirmation(id=_new_id("conf"), job_id=job.id,
                                status=CustomerConfirmationStatus.PENDING.value, requested_at=now))
    db.flush()
    return job, rows


# --- Customer: confirmation decision ---------------------------------------


def record_customer_decision(
    db: Session, job: Job, *, confirmed: bool, reason: str | None, now: datetime,
    actor: JobActor = CUSTOMER,
) -> CustomerConfirmation:
    """Confirmed: EVIDENCE_SUBMITTED -> CUSTOMER_CONFIRMATION -> QUALITY_REVIEW
    and a PENDING review opens. Declined: the reason is recorded and the job
    stays EVIDENCE_SUBMITTED (the customer may decide again, as in the app).
    The caller has already established that the principal is the job's
    customer. `actor` is the customer's event actor: the anonymous CUSTOMER
    for the per-job dev principal, the customer account (Module 55D) when
    known."""
    if JobStatus(job.status) != JobStatus.EVIDENCE_SUBMITTED:
        raise ApiError(ErrorCode.CONFLICT, "This job is not awaiting customer confirmation.",
                       details={"current_status": job.status})
    confirmation = confirmation_for(db, job.id)
    if confirmation is None or confirmation.status == CustomerConfirmationStatus.CONFIRMED.value:
        raise ApiError(ErrorCode.CONFLICT, "This job is not awaiting customer confirmation.")

    new_status = CustomerConfirmationStatus.CONFIRMED if confirmed else CustomerConfirmationStatus.DECLINED
    moved = db.execute(
        update(CustomerConfirmation)
        .where(CustomerConfirmation.id == confirmation.id,
               CustomerConfirmation.status == confirmation.status)
        .values(status=new_status.value, decided_at=now, note=reason, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        raise ApiError(ErrorCode.CONFLICT, "This confirmation was changed by another request.")

    if confirmed:
        # Two guarded steps, one event each: the customer's confirmation,
        # then the automatic system step into review.
        current = check_path(job, [JobStatus.CUSTOMER_CONFIRMATION, JobStatus.QUALITY_REVIEW])
        compare_and_set(db, job, expected=current, target=JobStatus.CUSTOMER_CONFIRMATION, now=now,
                        actor=actor)
        compare_and_set(db, job, expected=JobStatus.CUSTOMER_CONFIRMATION, target=JobStatus.QUALITY_REVIEW,
                        now=now, actor=SYSTEM)
        db.add(QualityReview(id=_new_id("qrev"), job_id=job.id,
                             status=QualityReviewStatus.PENDING.value, created_at=now))
    else:
        record_job_event(db, job_id=job.id, event_type=JobEventType.CUSTOMER_DECLINED, actor=actor,
                         now=now, metadata={"reason": reason})
    db.flush()
    db.refresh(confirmation)
    return confirmation


# --- Quality: review decision ----------------------------------------------


def record_quality_decision(
    db: Session, job: Job, *, passed: bool, reason: str | None, issue_type: QualityIssueType,
    reviewer_id: str, now: datetime, evidence_verifier: EvidenceVerifier | None = None,
    require_evidence_for_all_jobs: bool = False,
) -> tuple[QualityReview, QualityIssue | None]:
    """QUALITY_REVIEW -> COMPLETED (pass) or RE_CLEAN_REQUIRED (fail, which
    raises an OPEN quality issue described by the reason and links it to
    the review). No re-clean scheduling or dispatch happens here.

    Phase 2.4C, for a follow-up re-clean job only: a pass first needs
    verifiable evidence (`app/reclean/evidence.py`; 409, nothing written —
    `evidence_verifier` defaults to `NoEvidenceStore`, which verifies
    nothing), and the decision then updates the re-clean chain
    (`app/reclean/chain.after_quality_decision`) in this transaction.

    Phase 2.5B (U7): with `require_evidence_for_all_jobs`
    (EVIDENCE_STORAGE_REQUIRED) the same evidence gate applies to every job's
    pass. The verifier re-reads each stored photo; if storage is unavailable
    the pass is 503 and nothing is written."""
    target = JobStatus.COMPLETED if passed else JobStatus.RE_CLEAN_REQUIRED
    current = check_path(job, [target])
    review = review_for(db, job.id)
    if review is None or review.status != QualityReviewStatus.PENDING.value:
        raise ApiError(ErrorCode.CONFLICT, "This job has no pending quality review.")
    if passed and (job.re_clean_of_job_id is not None or require_evidence_for_all_jobs):
        require_verifiable_evidence(evidence_rows(db, job.id), evidence_verifier or NoEvidenceStore())

    issue = None
    if not passed:
        issue = QualityIssue(id=_new_id("issue"), job_id=job.id, issue_type=issue_type.value,
                             status=QualityIssueStatus.OPEN.value, description=reason or "",
                             created_at=now, updated_at=now)
        db.add(issue)
        db.flush()

    moved = db.execute(
        update(QualityReview)
        .where(QualityReview.id == review.id, QualityReview.status == QualityReviewStatus.PENDING.value)
        .values(status=(QualityReviewStatus.PASSED if passed else QualityReviewStatus.FAILED).value,
                reviewer_id=reviewer_id, reviewed_at=now, note=reason,
                issue_id=issue.id if issue else None, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount  # type: ignore[attr-defined]
    if moved != 1:
        raise ApiError(ErrorCode.CONFLICT, "This quality review was changed by another request.")
    compare_and_set(db, job, expected=current, target=target, now=now,
                    actor=JobActor.quality_reviewer(reviewer_id),
                    metadata=None if passed else {"reason": reason, "issue_id": issue.id if issue else None})
    after_quality_decision(db, job, passed=passed, new_issue=issue, actor=JobActor.quality_reviewer(reviewer_id),
                           now=now)
    db.flush()
    db.refresh(review)
    return review, issue
