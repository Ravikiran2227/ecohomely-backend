"""Instant Cycle 3: worker onboarding and KYC review rules.

Applicant: one open application per sign-in (UID); documents carry the last
4 characters only and a declaration. Operations: start the review, verify or
reject each document, then approve or reject the application. Approval needs
every required document `verified` and CREATES the worker linked to the
applicant's UID — the explicit Operations action the identity rule needs.
The new worker is not dispatchable until Operations set skills,
qualifications, availability, capacity, territory and schedule."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.identity import WorkforceType
from app.core.errors import ApiError, ErrorCode
from app.eligibility.catalog import SERVICES, service_name
from app.onboarding.identity import Applicant
from app.onboarding.models import (
    OPEN_APPLICATION, ApplicationActorType, ApplicationEventType, ApplicationStatus, DocumentStatus, DocumentType,
    WorkerApplication, WorkerApplicationEvent, WorkerKycDocument,
)
from app.workers.models import WORKER_AUTH_PROVIDER_FIREBASE, Worker


def _event(db: Session, application: WorkerApplication, event_type: ApplicationEventType,
           actor_type: ApplicationActorType, actor_id: str, now: datetime,
           details: dict[str, Any] | None = None) -> None:
    db.add(WorkerApplicationEvent(application_id=application.id, event_type=event_type.value,
                                  actor_type=actor_type.value, actor_id=actor_id, details=details, created_at=now))


def _conflict(message: str, reason: str, **details: object) -> ApiError:
    return ApiError(ErrorCode.CONFLICT, message, details={"reason": reason, **details})


def latest_for(db: Session, uid: str) -> WorkerApplication | None:
    return db.scalar(select(WorkerApplication).where(WorkerApplication.auth_subject == uid)
                     .order_by(WorkerApplication.created_at.desc(), WorkerApplication.id.desc()).limit(1))


def submit(db: Session, applicant: Applicant, *, name: str, service_categories: list[str],
           preferred_area: str | None, now: datetime, home_pincode: str | None = None,
           requested_pincodes: list[str] | None = None) -> WorkerApplication:
    unknown = sorted({c for c in service_categories if c not in SERVICES})
    if unknown:
        raise ApiError(ErrorCode.VALIDATION, "Unknown service category.",
                       details={"reason": "service_unknown", "service_ids": unknown})
    if db.scalar(select(Worker.id).where(Worker.auth_provider == WORKER_AUTH_PROVIDER_FIREBASE,
                                         Worker.auth_subject == applicant.uid)):
        raise _conflict("This sign-in already belongs to a worker account.", "already_a_worker")
    current = latest_for(db, applicant.uid)
    if current is not None and ApplicationStatus(current.status) in OPEN_APPLICATION:
        raise _conflict("You already have an application in progress.", "application_exists",
                        application_id=current.id)
    application = WorkerApplication(
        id=f"wap-{uuid4().hex}", auth_subject=applicant.uid, phone=applicant.phone, name=name,
        service_categories=sorted(set(service_categories)), preferred_area=preferred_area,
        home_pincode=home_pincode, requested_pincodes=sorted(set(requested_pincodes)) if requested_pincodes else None,
        status=ApplicationStatus.SUBMITTED.value, created_at=now, updated_at=now)
    try:
        with db.begin_nested():
            db.add(application)
            db.flush()
    except IntegrityError:
        raise _conflict("You already have an application in progress.", "application_exists") from None
    _event(db, application, ApplicationEventType.SUBMITTED, ApplicationActorType.APPLICANT, applicant.uid, now)
    db.flush()
    return application


def mine(db: Session, applicant: Applicant) -> WorkerApplication:
    application = latest_for(db, applicant.uid)
    if application is None:
        raise ApiError(ErrorCode.NOT_FOUND, "No application found.")
    return application


def documents(db: Session, application_id: str) -> list[WorkerKycDocument]:
    return list(db.scalars(select(WorkerKycDocument).where(WorkerKycDocument.application_id == application_id)
                           .order_by(WorkerKycDocument.doc_type)))


def require_verified_kyc_upload(db: Session, application: WorkerApplication, doc_type: DocumentType,
                                upload_id: str) -> None:
    """T-M2 / T-M2b (E-04, handover 10F/10H): a document may name the upload holding its file, and the reviewed document
    is bound to that file: the upload has to be this applicant's, for this document type, and verified (the KYC store,
    `app.kyc`). Without a store no upload exists, so every reference is refused 422 `upload_not_verified` (fail closed)."""
    from app.kyc.service import verified_upload_for

    verified_upload_for(db, application, doc_type, upload_id)


def submit_document(db: Session, applicant: Applicant, doc_type: DocumentType, number_last4: str | None,
                    now: datetime, upload_id: str | None = None) -> WorkerKycDocument:
    application = mine(db, applicant)
    if ApplicationStatus(application.status) not in OPEN_APPLICATION:
        raise _conflict("This application is already decided.", "application_decided", status=application.status)
    if upload_id is not None:
        require_verified_kyc_upload(db, application, doc_type, upload_id)
    document = db.scalar(select(WorkerKycDocument).where(WorkerKycDocument.application_id == application.id,
                                                         WorkerKycDocument.doc_type == doc_type.value))
    if document is not None and document.status == DocumentStatus.VERIFIED.value:
        raise _conflict("This document is already verified.", "document_verified", doc_type=doc_type.value)
    if document is None:
        document = WorkerKycDocument(id=f"kyc-{uuid4().hex}", application_id=application.id, doc_type=doc_type.value,
                                     created_at=now, declaration=True, status=DocumentStatus.SUBMITTED.value,
                                     updated_at=now)
        db.add(document)
    if upload_id is not None:
        taken = db.scalar(select(WorkerKycDocument.id).where(WorkerKycDocument.upload_id == upload_id,
                                                              WorkerKycDocument.id != document.id))
        if taken is not None:  # one file, one document
            raise ApiError(ErrorCode.VALIDATION, "This upload is already bound to another document.",
                           details={"reason": "upload_already_used", "doc_type": doc_type.value})
    document.upload_id = upload_id  # a resubmission replaces the bound file (or clears it when none is named)
    document.number_last4, document.declaration = number_last4, True
    document.status, document.decision_reason, document.verified_by, document.verified_at = (
        DocumentStatus.SUBMITTED.value, None, None, None)
    document.updated_at = now
    application.updated_at = now
    db.flush()
    _event(db, application, ApplicationEventType.DOCUMENT_SUBMITTED, ApplicationActorType.APPLICANT, applicant.uid,
           now, {"doc_type": doc_type.value})
    db.flush()
    return document


# --- Operations ------------------------------------------------------------------------------------------------


def load(db: Session, application_id: str) -> WorkerApplication:
    application = db.get(WorkerApplication, application_id)
    if application is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Application not found.")
    return application


def queue(db: Session, status: ApplicationStatus | None, limit: int, offset: int) -> tuple[list[WorkerApplication], int]:
    query = select(WorkerApplication)
    if status is not None:
        query = query.where(WorkerApplication.status == status.value)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(WorkerApplication.created_at, WorkerApplication.id).limit(limit).offset(offset))
    return list(rows), total


def events(db: Session, application_id: str) -> list[WorkerApplicationEvent]:
    return list(db.scalars(select(WorkerApplicationEvent).where(WorkerApplicationEvent.application_id == application_id)
                           .order_by(WorkerApplicationEvent.id)))


def _locked(db: Session, application_id: str) -> WorkerApplication:
    application = db.scalar(select(WorkerApplication).where(WorkerApplication.id == application_id).with_for_update())
    if application is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Application not found.")
    return application


def start_review(db: Session, application_id: str, operator: str, now: datetime) -> WorkerApplication:
    application = _locked(db, application_id)
    if application.status != ApplicationStatus.SUBMITTED.value:
        raise _conflict("Only a submitted application can move to review.", "not_submitted", status=application.status)
    application.status, application.updated_at = ApplicationStatus.UNDER_REVIEW.value, now
    _event(db, application, ApplicationEventType.REVIEW_STARTED, ApplicationActorType.OPERATIONS, operator, now)
    db.flush()
    return application


def decide_document(db: Session, application_id: str, doc_type: DocumentType, verified: bool, reason: str | None,
                    operator: str, now: datetime) -> WorkerKycDocument:
    application = _locked(db, application_id)
    if application.status != ApplicationStatus.UNDER_REVIEW.value:
        raise _conflict("Start the review before deciding documents.", "not_under_review", status=application.status)
    if not verified and not reason:
        raise ApiError(ErrorCode.VALIDATION, "A rejection needs a reason.", details={"reason": "reason_required"})
    document = db.scalar(select(WorkerKycDocument).where(WorkerKycDocument.application_id == application.id,
                                                         WorkerKycDocument.doc_type == doc_type.value))
    if document is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Document not submitted.")
    if document.status != DocumentStatus.SUBMITTED.value:
        raise _conflict("This document has already been decided.", "document_decided", status=document.status)
    document.status = (DocumentStatus.VERIFIED if verified else DocumentStatus.REJECTED).value
    document.decision_reason, document.verified_by, document.verified_at, document.updated_at = (
        reason, operator, now, now)
    application.updated_at = now
    _event(db, application,
           ApplicationEventType.DOCUMENT_VERIFIED if verified else ApplicationEventType.DOCUMENT_REJECTED,
           ApplicationActorType.OPERATIONS, operator, now, {"doc_type": doc_type.value, **({"reason": reason} if reason else {})})
    db.flush()
    return document


def decide(db: Session, application_id: str, approve: bool, reason: str | None, operator: str, now: datetime, *,
           required_documents: tuple[str, ...], workforce_type: WorkforceType,
           service_category: str | None, active: bool = True,
           service_pincodes: list[str] | None = None) -> WorkerApplication:
    """`active=False` (Cycle 4, INSTANT_WORKER_ACTIVATION_ENABLED): the approved
    worker is created inactive; Operations activate it explicitly.

    T-M2 (E-03, handover 10F): `service_pincodes` are the final service pincodes Operations approve (they may differ
    from what the partner requested); each must be in the service-area table (422 `pincode_unknown`). Only on approval."""
    application = _locked(db, application_id)
    if application.status != ApplicationStatus.UNDER_REVIEW.value:
        raise _conflict("Only an application under review can be decided.", "not_under_review",
                        status=application.status)
    if service_pincodes and not approve:
        raise ApiError(ErrorCode.VALIDATION, "Service pincodes are set only on approval.",
                       details={"reason": "pincodes_only_on_approval"})
    if service_pincodes:
        from app.service_area.status_models import ServiceAreaPincode

        wanted = sorted(set(service_pincodes))
        known = set(db.scalars(select(ServiceAreaPincode.pincode).where(ServiceAreaPincode.pincode.in_(wanted))))
        if unknown_pins := [p for p in wanted if p not in known]:
            raise ApiError(ErrorCode.VALIDATION, "Unknown service pincode.",
                           details={"reason": "pincode_unknown", "pincodes": unknown_pins})
    if not approve:
        if not reason:
            raise ApiError(ErrorCode.VALIDATION, "A rejection needs a reason.", details={"reason": "reason_required"})
        application.status = ApplicationStatus.REJECTED.value
    else:
        verified = {d.doc_type for d in documents(db, application.id) if d.status == DocumentStatus.VERIFIED.value}
        missing = [d for d in required_documents if d not in verified]
        if missing:
            raise _conflict("Every required document must be verified first.", "kyc_incomplete", missing=missing)
        category = service_category or application.service_categories[0]
        if category not in SERVICES:
            raise ApiError(ErrorCode.VALIDATION, "Unknown service category.", details={"reason": "service_unknown"})
        # Existing worker rows may hold the national form (e.g. "9876543210").
        forms = {application.phone, *([application.phone[3:]] if application.phone.startswith("+91") else [])}
        if db.scalar(select(Worker.id).where(Worker.phone.in_(forms))):
            raise _conflict("A worker with this phone number already exists.", "phone_in_use")
        if db.scalar(select(Worker.id).where(Worker.auth_provider == WORKER_AUTH_PROVIDER_FIREBASE,
                                             Worker.auth_subject == application.auth_subject)):
            raise _conflict("This sign-in already belongs to a worker account.", "identity_in_use")
        worker = Worker(id=f"w-{uuid4().hex[:12]}", workforce_type=workforce_type.value, name=application.name,
                        phone=application.phone, service_category=service_name(category), active=active,
                        auth_provider=WORKER_AUTH_PROVIDER_FIREBASE, auth_subject=application.auth_subject)
        db.add(worker)
        db.flush()
        application.status, application.worker_id = ApplicationStatus.APPROVED.value, worker.id
        if service_pincodes:
            application.approved_pincodes = sorted(set(service_pincodes))
            from app.gates.service import grant_pincodes  # T-M2b: the rows dispatch and activation read

            grant_pincodes(db, worker.id, application.approved_pincodes, operator, now)
    application.decision_reason, application.reviewed_by, application.reviewed_at = reason, operator, now
    application.updated_at = now
    _event(db, application, ApplicationEventType.APPROVED if approve else ApplicationEventType.REJECTED,
           ApplicationActorType.OPERATIONS, operator, now,
           {k: v for k, v in {"reason": reason, "worker_id": application.worker_id,
                              "service_pincodes": application.approved_pincodes if approve else None}.items() if v})
    db.flush()
    return application
