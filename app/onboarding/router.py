"""Instant Cycle 3: onboarding / KYC routes (INSTANT_WORKER_ONBOARDING_ENABLED;
absent — 404 — while off).

Applicant (verified worker sign-in, not yet a worker):
    POST /worker/applications · GET /worker/applications/me
    PUT  /worker/applications/me/documents/{doc_type}
Operations:
    GET  /operations/worker-applications?status=&limit=&offset= · GET /operations/worker-applications/{id}
    POST /operations/worker-applications/{id}/start-review
    POST /operations/worker-applications/{id}/documents/{doc_type}/decision  {"decision", "reason"?}
    POST /operations/worker-applications/{id}/decision  {"decision", "reason"?, "workforce_type"?, "service_category"?}

Never a full identity-document number (last 4 only); no document images."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.onboarding import service
from app.onboarding.identity import CurrentApplicant, SensitiveApplicant
from app.onboarding.models import (
    ApplicationStatus, DocumentType, WorkerApplication, WorkerApplicationEvent, WorkerKycDocument,
)
from app.workers.dependencies import DbSession

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]
Area = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ServiceId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Pincode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[1-9][0-9]{5}$")]
UploadId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
MAX_SERVICE_PINCODES = 10


def _utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


class _Times(BaseModel):
    @field_serializer("*", when_used="always", check_fields=False)
    def _as_utc(self, value: Any) -> Any:
        return _utc(value) if isinstance(value, datetime) else value


class ApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    service_categories: Annotated[list[ServiceId], Field(min_length=1, max_length=5)]
    preferred_area: Area | None = None
    # T-M2 (E-03, handover 10F; additive, optional): the partner states a home pincode and the pincodes they ask to
    # serve. Operations approve the final service pincodes at the decision; the partner never sets them.
    home_pincode: Pincode | None = None
    requested_pincodes: Annotated[list[Pincode], Field(min_length=1, max_length=MAX_SERVICE_PINCODES)] | None = None
    # S1-T3 (E-03, PROPOSED R1 section 2; additive, optional): `solo` (default) or `team`; changeable before gate 3
    # through `PUT /worker/applications/me/partner-type`.
    partner_type: Literal["solo", "team"] | None = None
    # 0068 (additive, optional): years of experience and a short description of the partner's work.
    experience_years: Annotated[int, Field(ge=0, le=60)] | None = None
    about: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None


class DocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number_last4: Annotated[str, Field(pattern=r"^[0-9A-Za-z]{4}$")] | None = None
    declaration: Literal[True]
    # T-M2 (E-04, handover 10F): the KYC upload holding this document's file (bound to the reviewed document).
    upload_id: UploadId | None = None


class DocumentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["verified", "rejected"]
    reason: Reason | None = None


class ApplicationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    reason: Reason | None = None
    workforce_type: WorkforceType = WorkforceType.VENDOR_WORKER
    service_category: ServiceId | None = None
    # T-M2 (E-03): the final service pincodes Operations approve (approval only; each must be in the area table).
    service_pincodes: Annotated[list[Pincode], Field(min_length=1, max_length=MAX_SERVICE_PINCODES)] | None = None


class DocumentResponse(_Times):
    doc_type: DocumentType
    status: str
    number_last4: str | None
    decision_reason: str | None
    verified_at: datetime | None
    updated_at: datetime
    upload_id: str | None = None  # T-M2b (E-04): the KYC file this document is bound to

    @classmethod
    def of(cls, d: WorkerKycDocument) -> "DocumentResponse":
        return cls(doc_type=DocumentType(d.doc_type), status=d.status, number_last4=d.number_last4,
                   decision_reason=d.decision_reason, verified_at=d.verified_at, updated_at=d.updated_at,
                   upload_id=d.upload_id)


class ApplicationResponse(_Times):
    id: str
    status: ApplicationStatus
    name: str
    phone_last4: str
    service_categories: list[str]
    preferred_area: str | None
    home_pincode: str | None = None
    requested_pincodes: list[str] = []
    approved_pincodes: list[str] = []
    partner_type: str = "solo"  # S1-T3 (E-03): null in the store = solo
    experience_years: int | None = None
    about: str | None = None
    decision_reason: str | None
    worker_id: str | None
    required_documents: list[str]
    documents: list[DocumentResponse]
    submitted_at: datetime
    updated_at: datetime

    @classmethod
    def build(cls, a: WorkerApplication, docs: list[WorkerKycDocument], required: tuple[str, ...]) -> "ApplicationResponse":
        return cls(id=a.id, status=ApplicationStatus(a.status), name=a.name, phone_last4=a.phone[-4:],
                   service_categories=list(a.service_categories), preferred_area=a.preferred_area,
                   home_pincode=a.home_pincode, requested_pincodes=list(a.requested_pincodes or []),
                   approved_pincodes=list(a.approved_pincodes or []), partner_type=a.partner_type or "solo",
                   experience_years=a.experience_years, about=a.about,
                   decision_reason=a.decision_reason, worker_id=a.worker_id, required_documents=list(required),
                   documents=[DocumentResponse.of(d) for d in docs], submitted_at=a.created_at, updated_at=a.updated_at)


class ApplicationEventResponse(_Times):
    event_type: str
    actor_type: str
    details: dict[str, Any] | None
    created_at: datetime

    @classmethod
    def of(cls, e: WorkerApplicationEvent) -> "ApplicationEventResponse":
        return cls(event_type=e.event_type, actor_type=e.actor_type, details=e.details, created_at=e.created_at)


class OperationsApplicationResponse(ApplicationResponse):
    phone: str
    reviewed_by: str | None
    reviewed_at: datetime | None
    events: list[ApplicationEventResponse]
    # CR-B-S2-2 / I-17 (staff read E-06 only): the partner's newest training assignment, for E-14.
    training_assignment_id: str | None = None
    training_assignment_status: str | None = None


class OperationsApplicationPage(BaseModel):
    items: list[ApplicationResponse]
    limit: int
    offset: int
    total: int
    has_more: bool


def _required(request: Request) -> tuple[str, ...]:
    return request.app.state.settings.kyc_required_documents


applicant_router = APIRouter(prefix="/worker/applications", tags=["onboarding"])
dev_operations_router = APIRouter(prefix="/dev/operations/worker-applications", tags=["dev operations"])


@applicant_router.post("", response_model=ApplicationResponse, status_code=201)
def apply(body: ApplicationRequest, request: Request, applicant: CurrentApplicant, db: DbSession,
          now: Now) -> ApplicationResponse:
    """409 `application_exists` / `already_a_worker` / `gate_order` (T-M2b: gate 1, Regular approval, not passed while
    `INSTANT_GATES_ENFORCED`); 422 `service_unknown`."""
    if request.app.state.settings.instant_gates_enforced:
        from app.gates.service import ensure_gates_passed

        ensure_gates_passed(db, applicant.uid, 2, now, required_documents=_required(request))
    if body.partner_type == "team" and not request.app.state.settings.instant_teams_enabled:
        raise ApiError(ErrorCode.VALIDATION, "Team partners are not available yet.",
                       details={"reason": "teams_not_enabled", "field": "partner_type"})
    application = service.submit(db, applicant, name=body.name, service_categories=body.service_categories,
                                 preferred_area=body.preferred_area, now=now, home_pincode=body.home_pincode,
                                 requested_pincodes=body.requested_pincodes)
    application.experience_years = body.experience_years
    application.about = body.about or None
    db.flush()
    if body.partner_type == "team":  # S1-T3 (E-03): stored only when not the default
        application.partner_type = "team"
        db.flush()
    return ApplicationResponse.build(application, [], _required(request))


@applicant_router.get("/me", response_model=ApplicationResponse)
def my_application(request: Request, applicant: CurrentApplicant, db: DbSession) -> ApplicationResponse:
    application = service.mine(db, applicant)
    return ApplicationResponse.build(application, service.documents(db, application.id), _required(request))


class ApplicantStatusResponse(BaseModel):
    """Cycle 4: where an applicant stands, including activation."""

    application_id: str
    application_status: ApplicationStatus
    worker_id: str | None
    worker_active: bool | None


@applicant_router.get("/me/status", response_model=ApplicantStatusResponse)
def my_status(applicant: CurrentApplicant, db: DbSession) -> ApplicantStatusResponse:
    """`worker_active` is null until approval; false = approved, awaiting Ops activation."""
    from app.workers.models import Worker

    application = service.mine(db, applicant)
    worker = db.get(Worker, application.worker_id) if application.worker_id else None
    return ApplicantStatusResponse(application_id=application.id,
                                   application_status=ApplicationStatus(application.status),
                                   worker_id=application.worker_id, worker_active=worker.active if worker else None)


@applicant_router.put("/me/documents/{doc_type}", response_model=DocumentResponse)
def submit_document(doc_type: DocumentType, body: DocumentRequest, applicant: SensitiveApplicant, db: DbSession,
                    now: Now) -> DocumentResponse:
    """(Re)submits a document's last 4 characters + declaration. 409
    `application_decided` / `document_verified`. R1 identity (O-5): a KYC /
    bank detail change, so the session is revocation-checked."""
    return DocumentResponse.of(service.submit_document(db, applicant, doc_type, body.number_last4, now,
                                                       upload_id=body.upload_id))


def _ops_view(request: Request, db: DbSession, a: WorkerApplication) -> OperationsApplicationResponse:
    base = ApplicationResponse.build(a, service.documents(db, a.id), _required(request)).model_dump()
    return OperationsApplicationResponse(**base, phone=a.phone, reviewed_by=a.reviewed_by, reviewed_at=a.reviewed_at,
                                         events=[ApplicationEventResponse.of(e) for e in service.events(db, a.id)])


def ops_queue(request: Request, _: OperationsActor, db: DbSession, status: ApplicationStatus | None = None,
              limit: Annotated[int, Query(ge=1, le=100)] = 50,
              offset: Annotated[int, Query(ge=0)] = 0) -> OperationsApplicationPage:
    """Oldest first (the review queue)."""
    rows, total = service.queue(db, status, limit, offset)
    return OperationsApplicationPage(
        items=[ApplicationResponse.build(r, service.documents(db, r.id), _required(request)) for r in rows],
        limit=limit, offset=offset, total=total, has_more=offset + len(rows) < total)


def ops_detail(application_id: str, request: Request, _: OperationsActor, db: DbSession) -> OperationsApplicationResponse:
    return _ops_view(request, db, service.load(db, application_id))


def ops_start_review(application_id: str, request: Request, actor: OperationsActor, db: DbSession,
                     now: Now) -> OperationsApplicationResponse:
    return _ops_view(request, db, service.start_review(db, application_id, actor.subject, now))


def ops_decide_document(application_id: str, doc_type: DocumentType, body: DocumentDecision, request: Request,
                        actor: OperationsActor, db: DbSession, now: Now) -> OperationsApplicationResponse:
    service.decide_document(db, application_id, doc_type, body.decision == "verified", body.reason, actor.subject, now)
    return _ops_view(request, db, service.load(db, application_id))


def ops_decide(application_id: str, body: ApplicationDecision, request: Request, actor: OperationsActor,
               db: DbSession, now: Now) -> OperationsApplicationResponse:
    """Approval needs every required document verified (409 `kyc_incomplete`)
    and creates the worker linked to the applicant's sign-in."""
    gated = request.app.state.settings.instant_worker_activation_enabled  # Cycle 4: Ops-controlled activation
    application = service.decide(db, application_id, body.decision == "approved", body.reason, actor.subject, now,
                                 required_documents=_required(request), workforce_type=body.workforce_type,
                                 service_category=body.service_category, active=not gated,
                                 service_pincodes=body.service_pincodes)
    if gated and application.worker_id and body.decision == "approved":
        from app.activation.models import StatusEventType
        from app.activation.service import record

        record(db, application.worker_id, StatusEventType.CREATED_INACTIVE, actor_id=actor.subject,
               reason="approved application; awaiting activation", now=now)
    return _ops_view(request, db, application)


dev_operations_router.add_api_route("", ops_queue, methods=["GET"], response_model=OperationsApplicationPage)
dev_operations_router.add_api_route("/{application_id}", ops_detail, methods=["GET"],
                                    response_model=OperationsApplicationResponse)
dev_operations_router.add_api_route("/{application_id}/start-review", ops_start_review, methods=["POST"],
                                    response_model=OperationsApplicationResponse)
dev_operations_router.add_api_route("/{application_id}/documents/{doc_type}/decision", ops_decide_document,
                                    methods=["POST"], response_model=OperationsApplicationResponse)
dev_operations_router.add_api_route("/{application_id}/decision", ops_decide, methods=["POST"],
                                    response_model=OperationsApplicationResponse)
