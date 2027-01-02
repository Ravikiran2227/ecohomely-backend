"""T-M2b (contract S1, E-01, E-02, E-06 to E-12, E-14, E-15, E-41): the onboarding gates through the P4 staff roles.

Partner (applicant sign-in):
    GET  /worker/instant-gates                                 E-02  the seven gates and the next action
    POST /worker/subscription/trial                            E-10  the 7-day Solo trial (gate 3 passed), Idempotency-Key
    GET  /worker/subscription                                  E-11

Staff, always mounted (new routes):
    PUT  /operations/partner-identities/{uid}/regular-approval E-01  PM / DH(D2): records gate 1 (CR-T12: the contract's
                                                                     path needs a worker row, which does not exist yet)
    GET  /operations/worker-applications/{id}/documents/{doc_type}/file   E-41  VO, DH(D11): the KYC file, every read audited

Staff, mounted INSTEAD of the earlier Operations-role routes while INSTANT_GATES_ENFORCED (same paths, P4 roles):
    GET  /operations/worker-applications, .../{id}             E-06  VO, DH(D11), AU read; phone masked
    POST /operations/worker-applications/{id}/start-review     E-07  VO
    POST /operations/worker-applications/{id}/documents/{doc_type}/decision   E-08  VO
    POST /operations/worker-applications/{id}/decision         E-09  VO or DH(D11): gate 3
    POST /operations/workers/{id}/training                     E-12  TR
    POST /operations/training/{assignment_id}/assessment       E-14  TR: gate 5
    GET/POST /operations/workers/{id}/activation               E-15  IO or DH(D4): gate 6 (three different people)

Every staff action writes an append-only audit event (actor, role, reason code, before/after)."""

from datetime import UTC, datetime
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select

from app.activation import service as activation
from app.activation.models import StatusEventType
from app.audit.service import record as audit
from app.auth.staff_roles import StaffActor, ensure_head_of, require_staff_role
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers.schemas import IDEMPOTENCY_KEY_PATTERN
from app.gates import service
from app.gates.models import GateOutcome
from app.gates.regular_directory import DirectoryUnavailable, directory_of
from app.idempotency.service import run_once
from app.kyc import service as kyc
from app.onboarding import service as onboarding
from app.onboarding.identity import CurrentApplicant
from app.onboarding.models import ApplicationStatus, DocumentStatus, DocumentType, WorkerKycDocument
from app.onboarding.router import (
    ApplicationDecision, ApplicationResponse, OperationsApplicationPage, OperationsApplicationResponse, _ops_view,
)
from app.service_area.router import _refusals_roll_back
from app.staff.models import Department
from app.staff.models import StaffRole as R
from app.training import service as training
from app.training.models import AssessmentResult, WorkerTrainingAssignment
from app.training.router import AssignmentResponse
from app.workers.dependencies import DbSession
from app.workers.models import Worker
from app.workspace.people import phone_masked

logger = logging.getLogger(__name__)
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY_PATTERN)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]

partner_router = APIRouter(prefix="/worker", tags=["onboarding"])
staff_new_router = APIRouter(prefix="/operations", tags=["operations"])
staff_router = APIRouter(prefix="/operations", tags=["operations"])  # supersedes the Operations-role routes


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _required(request: Request) -> tuple[str, ...]:
    return request.app.state.settings.kyc_required_documents


def _enforced(request: Request) -> bool:
    return bool(request.app.state.settings.instant_gates_enforced)


# --- partner --------------------------------------------------------------------------------------------------


@partner_router.get("/instant-gates")
def my_gates(request: Request, applicant: CurrentApplicant, db: DbSession, now: Now) -> dict[str, Any]:
    states = service.gate_states(db, applicant.uid, now, required_documents=_required(request))
    return {"gates": [{"gate": v.gate, "name": v.name, "state": v.state, "decided_at": _iso(v.decided_at),
                       "reason_code": v.reason_code} for v in states],
            "next_action": service.next_action(
                states, subscription_trial_enabled=request.app.state.settings.subscription_trial_enabled)}


def _subscription_view(sub: Any, now: datetime) -> dict[str, Any]:
    return {"plan": sub.plan if sub else None, "status": service.subscription_state(sub, now),
            "trial_ends_at": _iso(sub.trial_ends_at) if sub else None,
            "expires_at": _iso(sub.expires_at) if sub else None}


@partner_router.post("/subscription/trial", status_code=201)
def start_trial(request: Request, key: IdempotencyKey, applicant: CurrentApplicant, db: DbSession, now: Now,
                response: Response) -> dict[str, Any]:
    """409 `gate_order` (gate 3, verification, not passed; while INSTANT_GATES_ENFORCED), `trial_already_used`."""
    settings = request.app.state.settings
    if not settings.subscription_trial_enabled:
        raise ApiError(ErrorCode.FORBIDDEN, "A paid subscription is required before activation.",
                       details={"reason": "subscription_purchase_required"})

    def produce() -> tuple[int, Any]:
        if _enforced(request):
            service.ensure_gates_passed(db, applicant.uid, 4, now, required_documents=_required(request))
        sub = service.start_trial(db, applicant.uid, now, settings.subscription_trial_days)
        return 201, _subscription_view(sub, now)

    with _refusals_roll_back(db):
        code, payload, replayed = run_once(db, scope="worker.subscription.trial", actor=applicant.uid, key=key,
                                           body={}, now=now, produce=produce)
    response.status_code = 200 if replayed else code
    return payload


@partner_router.get("/subscription")
def my_subscription(request: Request, applicant: CurrentApplicant, db: DbSession, now: Now) -> dict[str, Any]:
    """E-11; S1-T3 (E-146): while INSTANT_TEAMS_ENABLED or SUBSCRIPTION_BILLING_ENABLED, the extended view (period,
    price from config, `renewable_from`, `payer`; a team member reads the team's). Otherwise unchanged."""
    settings = request.app.state.settings
    if settings.instant_teams_enabled or settings.subscription_billing_enabled:
        from app.subscriptions.service import view

        return view(db, applicant.uid, now, settings)
    return _subscription_view(service.subscription_for(db, applicant.uid), now)


# --- staff: new routes -------------------------------------------------------------------------------------------


class RegularApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    regular_approval_ref: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    reason_code: ReasonCode


@staff_new_router.get("/regular-partners")
def regular_partners(request: Request, actor: Annotated[StaffActor, Depends(require_staff_role(R.PM, R.DH))],
                     db: DbSession, limit: Annotated[int, Query(ge=1, le=50)] = 10,
                     offset: Annotated[int, Query(ge=0, le=100_000)] = 0) -> dict[str, Any]:
    """The Regular partners, each with whether gate 1 is recorded. Same people as may record it. 503 when the list is
    off or Firestore cannot be read; linking by sign-in id still works then."""
    ensure_head_of(actor, Department.D2, unless=frozenset({R.PM}))
    try:
        rows, total = directory_of(request.app.state).page(limit, offset)
    except DirectoryUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "The Regular partner list is not available.") from None
    except Exception as error:  # Firestore refusals and network faults: the type only, never a record or a key
        logger.error("Regular partner list could not be read (%s).", type(error).__name__)
        raise ApiError(ErrorCode.UNAVAILABLE, "The Regular partner list is not available.") from None
    items = []
    for row in rows:
        decision = service.latest_decision(db, row["uid"], 1)
        approved = decision is not None and decision.outcome == "passed"
        items.append({"uid": row["uid"], "name": row["name"], "phone_masked": phone_masked(row["phone"]) if row["phone"] else None,
                      "approved": approved, "regular_approval_ref": decision.reference if approved else None})
    return {"items": items, "limit": limit, "offset": offset, "total": total, "has_more": offset + limit < total}


@staff_new_router.put("/partner-identities/{uid}/regular-approval")
def link_regular_approval(uid: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S+$")],
                          body: RegularApprovalBody, actor: Annotated[StaffActor, Depends(require_staff_role(R.PM, R.DH))],
                          db: DbSession, now: Now) -> dict[str, Any]:
    """E-01 (gate 1): the partner's Regular approval (Firestore partner id) is linked to their sign-in. 422
    `regular_approval_missing` is not needed here: the reference is required by the body. Repeating is a no-op."""
    ensure_head_of(actor, Department.D2, unless=frozenset({R.PM}))
    previous = service.latest_decision(db, uid, 1)
    if previous is not None and previous.outcome == "passed":
        if previous.reference != body.regular_approval_ref:
            raise ApiError(ErrorCode.CONFLICT, "This sign-in is already linked to another Regular approval.",
                           details={"reason": "identity_already_linked"})
        return {"gate": 1, "state": "passed", "regular_approval_ref": previous.reference,
                "decided_by": previous.decided_by, "decided_at": _iso(previous.decided_at)}
    decision = service.record_decision(db, subject=uid, gate=1, outcome=GateOutcome.PASSED, actor=actor.subject,
                                       role=_role(actor, R.PM), reason_code=body.reason_code, now=now,
                                       reference=body.regular_approval_ref)
    audit(db, kind="worker.identity_linked", actor=actor.subject, subject=f"partner:{uid}", now=now, roles=actor.roles,
          department=Department.D2.value, reason_code=body.reason_code,
          after={"gate": 1, "regular_approval_ref": body.regular_approval_ref})
    return {"gate": 1, "state": "passed", "regular_approval_ref": decision.reference, "decided_by": actor.subject,
            "decided_at": _iso(now)}


def _role(actor: StaffActor, preferred: R) -> str:
    return (preferred if preferred in actor.roles else sorted(actor.roles, key=lambda r: r.value)[0]).value


KycReader = Annotated[StaffActor, Depends(require_staff_role(R.VO, R.DH))]


@staff_new_router.get("/worker-applications/{application_id}/documents/{doc_type}/file")
def read_kyc_file(application_id: str, doc_type: DocumentType, request: Request, actor: KycReader, db: DbSession,
                  now: Now) -> Response:
    """E-41: the verified KYC file of a document (VO, DH of D11). Every read is audited; never cached."""
    ensure_head_of(actor, Department.D11, unless=frozenset({R.VO}))
    storage = getattr(request.app.state, "kyc_storage", None)
    encryptor = getattr(request.app.state, "kyc_encryptor", None)
    if storage is None or encryptor is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "KYC storage is not configured.",
                       details={"reason": "kyc_storage_unavailable"})
    document = db.scalar(select(WorkerKycDocument).where(WorkerKycDocument.application_id == application_id,
                                                         WorkerKycDocument.doc_type == doc_type.value))
    if document is None or document.upload_id is None:
        raise ApiError(ErrorCode.NOT_FOUND, "File not available.", details={"reason": "file_not_available"})
    from app.kyc.models import KycUpload

    upload = db.get(KycUpload, document.upload_id)
    if upload is None:
        raise ApiError(ErrorCode.NOT_FOUND, "File not available.", details={"reason": "file_not_available"})
    data = kyc.read_file(storage, encryptor, upload, max_bytes=request.app.state.settings.kyc_upload_max_bytes)
    audit(db, kind="kyc.file_read", actor=actor.subject, subject=f"application:{application_id}", now=now,
          roles=actor.roles, department=Department.D11.value, reason_code=doc_type.value,
          after={"upload_id": upload.id})
    db.commit()  # the audit row is kept before the file leaves
    return Response(content=data, media_type=upload.content_type or "application/octet-stream",
                    headers={"Cache-Control": "no-store", "Content-Disposition": "inline"})


# --- staff: P4-role versions of the onboarding routes (mounted only while INSTANT_GATES_ENFORCED) -------------------

VerifierView = Annotated[StaffActor, Depends(require_staff_role(R.VO, R.DH, R.AU))]
# The list and one application (masked): the Training Officer picks whom to train (gate 5) and Instant
# Ops whom to activate (gate 6) here. Never the files.
ApplicationViewer = Annotated[StaffActor, Depends(require_staff_role(R.VO, R.DH, R.AU, R.TR, R.IO, legacy_alias=False))]
Verifier = Annotated[StaffActor, Depends(require_staff_role(R.VO))]
Decider = Annotated[StaffActor, Depends(require_staff_role(R.VO, R.DH))]
Trainer = Annotated[StaffActor, Depends(require_staff_role(R.TR))]
Activator = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH))]
ActivationViewer = Annotated[StaffActor, Depends(require_staff_role(R.IO, R.DH, R.SA, R.AU, R.OC))]


def _masked_view(request: Request, db: Any, application: Any) -> OperationsApplicationResponse:
    view = _ops_view(request, db, application)
    view.phone = "******" + application.phone[-4:]  # contact masked (E-06: unless a reveal, not built here)
    if application.worker_id is not None:  # CR-B-S2-2: the newest training assignment, for E-14
        latest = db.scalar(select(WorkerTrainingAssignment).where(
            WorkerTrainingAssignment.worker_id == application.worker_id)
            .order_by(WorkerTrainingAssignment.assigned_at.desc(), WorkerTrainingAssignment.id.desc()).limit(1))
        if latest is not None:
            view.training_assignment_id, view.training_assignment_status = latest.id, latest.status
    return view


@staff_router.get("/worker-applications", response_model=OperationsApplicationPage)
def list_applications(request: Request, actor: ApplicationViewer, db: DbSession,
                      status: ApplicationStatus | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50,
                      offset: Annotated[int, Query(ge=0)] = 0) -> OperationsApplicationPage:
    ensure_head_of(actor, Department.D11, unless=frozenset({R.VO, R.AU, R.TR, R.IO}))
    rows, total = onboarding.queue(db, status, limit, offset)
    return OperationsApplicationPage(
        items=[ApplicationResponse.build(r, onboarding.documents(db, r.id), _required(request)) for r in rows],
        limit=limit, offset=offset, total=total, has_more=offset + len(rows) < total)


@staff_router.get("/worker-applications/{application_id}", response_model=OperationsApplicationResponse)
def application_detail(application_id: str, request: Request, actor: ApplicationViewer,
                       db: DbSession) -> OperationsApplicationResponse:
    ensure_head_of(actor, Department.D11, unless=frozenset({R.VO, R.AU, R.TR, R.IO}))
    return _masked_view(request, db, onboarding.load(db, application_id))


@staff_router.post("/worker-applications/{application_id}/start-review", response_model=OperationsApplicationResponse)
def start_review(application_id: str, request: Request, actor: Verifier, db: DbSession,
                 now: Now) -> OperationsApplicationResponse:
    application = onboarding.start_review(db, application_id, actor.subject, now)
    audit(db, kind="application.review_started", actor=actor.subject, subject=f"application:{application_id}", now=now,
          roles=actor.roles, department=Department.D11.value, after={"status": application.status})
    return _masked_view(request, db, application)


class DocumentDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["verified", "rejected"]
    reason_code: ReasonCode | None = None

    @field_validator("decision", mode="before")
    @classmethod
    def _console_word(cls, value: Any) -> Any:
        """The deployed admin console sends "approved" for a verified document; normalised before any check reads it."""
        return "verified" if value == "approved" else value


@staff_router.post("/worker-applications/{application_id}/documents/{doc_type}/decision",
                   response_model=OperationsApplicationResponse)
def decide_document(application_id: str, doc_type: DocumentType, body: DocumentDecisionBody, request: Request,
                    actor: Verifier, db: DbSession, now: Now) -> OperationsApplicationResponse:
    """422 `reason_required` (a rejection needs `reason_code`), `upload_required` (a KYC store is configured and the
    document has no verified file bound to it)."""
    if body.decision == "verified" and request.app.state.settings.kyc_storage_provider != "none":
        document = db.scalar(select(WorkerKycDocument).where(WorkerKycDocument.application_id == application_id,
                                                             WorkerKycDocument.doc_type == doc_type.value))
        if document is not None and document.upload_id is None:
            raise ApiError(ErrorCode.VALIDATION, "A verified file must be bound to this document before it is verified.",
                           details={"reason": "upload_required", "doc_type": doc_type.value})
    onboarding.decide_document(db, application_id, doc_type, body.decision == "verified", body.reason_code,
                               actor.subject, now)
    audit(db, kind="kyc.document_decided", actor=actor.subject, subject=f"application:{application_id}", now=now,
          roles=actor.roles, department=Department.D11.value, reason_code=body.reason_code,
          after={"doc_type": doc_type.value, "decision": body.decision})
    return _masked_view(request, db, onboarding.load(db, application_id))


class NativeApplicationDecision(ApplicationDecision):
    """The earlier body (`reason` text) plus the contract's `reason_code`."""

    reason_code: ReasonCode | None = None


@staff_router.post("/worker-applications/{application_id}/decision", response_model=OperationsApplicationResponse)
def decide_application(application_id: str, body: NativeApplicationDecision, request: Request, actor: Decider,
                       db: DbSession, now: Now) -> OperationsApplicationResponse:
    """E-09 = gate 3. The worker is created INACTIVE: activation is gate 6 (IO). 409 `separation_of_duties`."""
    ensure_head_of(actor, Department.D11, unless=frozenset({R.VO}))
    application = onboarding.load(db, application_id)
    approve = body.decision == "approved"
    reason = body.reason or body.reason_code
    service.record_decision(db, subject=application.auth_subject, gate=3,
                            outcome=GateOutcome.PASSED if approve else GateOutcome.FAILED, actor=actor.subject,
                            role=_role(actor, R.VO), reason_code=body.reason_code or body.reason, now=now)
    decided = onboarding.decide(db, application_id, approve, reason, actor.subject, now,
                                required_documents=_required(request), workforce_type=body.workforce_type,
                                service_category=body.service_category, active=False,
                                service_pincodes=body.service_pincodes)
    if approve and decided.worker_id:
        activation.record(db, decided.worker_id, StatusEventType.CREATED_INACTIVE, actor_id=actor.subject,
                          reason="approved application; awaiting activation", now=now)
    audit(db, kind="application.decided", actor=actor.subject, subject=f"application:{application_id}", now=now,
          roles=actor.roles, department=Department.D11.value, reason_code=body.reason_code,
          before={"status": ApplicationStatus.UNDER_REVIEW.value}, after={"status": decided.status, "gate": 3})
    return _masked_view(request, db, decided)


class AssignTrainingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    training_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


@staff_router.get("/training-courses")
def training_courses(actor: Annotated[StaffActor, Depends(require_staff_role(R.TR, R.VO, R.DH))]) -> dict[str, Any]:
    """CR-B-S2-2 / I-17: the course ids E-12 accepts (the server copy of the app's course list; titles stay in the app)."""
    from app.training.catalog import COURSES

    return {"items": [{"training_id": cid, "service_id": c.service_id, "required": c.required}
                      for cid, c in COURSES.items()]}


@staff_router.post("/workers/{worker_id}/training", response_model=AssignmentResponse)
def assign_training(worker_id: str, body: AssignTrainingBody, request: Request, actor: Trainer, db: DbSession,
                    now: Now) -> AssignmentResponse:
    """E-12: assign a course; gate order: the partner needs gates 1 to 4 passed (409 `gate_order`)."""
    worker = db.get(Worker, worker_id)
    if worker is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    service.ensure_gates_passed(db, worker.auth_subject or "", 5, now, required_documents=_required(request))
    assignment = training.assign(db, worker_id, body.training_id, now)
    audit(db, kind="training.assigned", actor=actor.subject, subject=f"worker:{worker_id}", now=now, roles=actor.roles,
          department=Department.D11.value, after={"course_id": body.training_id})
    return AssignmentResponse.of(db, assignment)


class AssessmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: AssessmentResult
    score: Annotated[int, Field(ge=0, le=100)] | None = None
    reason_code: ReasonCode | None = None


@staff_router.post("/training/{assignment_id}/assessment")
def assess(assignment_id: str, body: AssessmentBody, actor: Trainer, db: DbSession, now: Now) -> dict[str, Any]:
    """E-14 = gate 5. 422 `reason_required` for a fail; 409 `separation_of_duties` (the verifier of this partner)."""
    assignment = db.get(WorkerTrainingAssignment, assignment_id)
    if assignment is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Training assignment not found.")
    worker = db.get(Worker, assignment.worker_id)
    if worker is None or not worker.auth_subject:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    if body.result is AssessmentResult.FAIL and not body.reason_code:
        raise ApiError(ErrorCode.VALIDATION, "A failed assessment needs a reason code.",
                       details={"reason": "reason_required"})
    passed = body.result is AssessmentResult.PASS
    service.record_decision(db, subject=worker.auth_subject, gate=5,
                            outcome=GateOutcome.PASSED if passed else GateOutcome.FAILED, actor=actor.subject,
                            role=R.TR.value, reason_code=body.reason_code, now=now)
    notes = f"score {body.score}" if body.score is not None else None
    assessment, _ = training.record_assessment(db, assignment, body.result, actor.subject, notes, now)
    audit(db, kind="training.assessed", actor=actor.subject, subject=f"worker:{worker.id}", now=now, roles=actor.roles,
          department=Department.D11.value, reason_code=body.reason_code,
          after={"result": body.result.value, "score": body.score, "gate": 5})
    return {"assessment_id": assessment.id, "assignment_id": assignment.id, "result": assessment.result,
            "score": body.score, "gate": {"gate": 5, "state": "passed" if passed else "failed"}}


class ActivationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["activate", "deactivate"]
    reason_code: ReasonCode


def _activation_view(db: Any, worker: Worker, now: datetime) -> dict[str, Any]:
    view = activation.view(db, worker.id)
    decision = service.latest_decision(db, worker.auth_subject or "", 6)
    return {"worker_id": worker.id, "instant_active": worker.active, "dispatch_ready": view.dispatch_ready,
            "missing": view.missing, "open_job_ids": view.open_job_ids,
            "activated_at": _iso(decision.decided_at) if decision and decision.outcome == "passed" and worker.active
            else None,
            "approved_pincodes": service.approved_pincodes_of(db, worker.id),
            "servable_pincodes": service.servable_pincodes_of(db, worker.id)}


@staff_router.get("/workers/{worker_id}/activation")
def get_activation(worker_id: str, actor: ActivationViewer, db: DbSession, now: Now) -> dict[str, Any]:
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO, R.SA, R.AU, R.OC}))
    return _activation_view(db, activation.load_worker(db, worker_id), now)


@staff_router.post("/workers/{worker_id}/activation")
def set_activation(worker_id: str, body: ActivationBody, request: Request, actor: Activator, db: DbSession,
                   now: Now) -> dict[str, Any]:
    """E-15 = gate 6 (IO or DH of D4; not the verifier or trainer of this partner). Activate needs gates 1 to 5 passed
    (409 `gate_order`), at least one approved service pincode that is Pilot or Live for Instant (409
    `no_servable_pincode`) and three different deciders (409 `separation_of_duties`). Repeating the current state is a
    no-op. Deactivate needs the reason code and no open job (409 `worker_has_open_jobs`)."""
    ensure_head_of(actor, Department.D4, unless=frozenset({R.IO}))
    worker = activation.load_worker(db, worker_id, lock=True)
    subject = worker.auth_subject or ""
    activate = body.action == "activate"
    if worker.active == activate:
        return _activation_view(db, worker, now)
    if activate:
        service.ensure_gates_passed(db, subject, 6, now, required_documents=_required(request))
        service.ensure_servable_pincode(db, worker_id)
    # Activation: three different people. Deactivation is never blocked by that rule (safety first).
    service.record_decision(db, subject=subject, gate=6, outcome=GateOutcome.PASSED if activate else GateOutcome.FAILED,
                            actor=actor.subject, role=_role(actor, R.IO), reason_code=body.reason_code, now=now,
                            check_separation=activate)
    activation.set_active(db, worker_id, activate, actor_id=actor.subject, reason=body.reason_code, now=now)
    audit(db, kind="worker.activated" if activate else "worker.deactivated", actor=actor.subject,
          subject=f"worker:{worker_id}", now=now, roles=actor.roles, department=Department.D4.value,
          reason_code=body.reason_code, before={"active": not activate}, after={"active": activate, "gate": 6})
    return _activation_view(db, worker, now)
