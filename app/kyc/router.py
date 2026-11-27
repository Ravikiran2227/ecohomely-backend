"""T-M2b (E-04 / E-40 KYC variant, handover 10H): the partner's KYC upload routes. Mounted only while a KYC store is
configured (`KYC_STORAGE_PROVIDER`, local development only); without one the routes do not exist and E-04 refuses any
`upload_id` (422 `upload_not_verified`).

    POST /worker/applications/me/uploads                      intent {doc_type, content_type, size_bytes}
    PUT  /worker/applications/me/uploads/{id}/content         the bytes (local development adapter)
    POST /worker/applications/me/uploads/{id}/complete        validate, encrypt (hook), store, set retention  {sha256?}
    GET  /worker/applications/me/uploads/{id}                 status

Revocation-checked sign-in (a KYC route), the applicant's own uploads only (another applicant's id is a 404)."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.kyc import service
from app.kyc.models import KycUpload
from app.kyc.service import KycPolicy
from app.onboarding import service as onboarding
from app.onboarding.identity import SensitiveApplicant
from app.onboarding.models import DocumentType
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/worker/applications/me/uploads", tags=["onboarding"])
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F]{64}$")]


class IntentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: DocumentType
    content_type: Literal["image/jpeg", "image/png", "application/pdf"]
    size_bytes: Annotated[int, Field(ge=1)]


class CompleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: Sha256 | None = None


def policy_of(request: Request) -> KycPolicy:
    s = request.app.state.settings
    return KycPolicy(max_bytes=s.kyc_upload_max_bytes, retention_days=int(s.kyc_retention_days or 0),
                     pending_ttl_minutes=s.kyc_pending_upload_ttl_minutes)


def _storage(request: Request):  # type: ignore[no-untyped-def]
    storage = getattr(request.app.state, "kyc_storage", None)
    encryptor = getattr(request.app.state, "kyc_encryptor", None)
    if storage is None or encryptor is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "KYC storage is not configured.",
                       details={"reason": "kyc_storage_unavailable"})
    return storage, encryptor


def _iso(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def view(upload: KycUpload) -> dict[str, object]:
    return {"upload_id": upload.id, "doc_type": upload.doc_type, "status": upload.status,
            "content_type": upload.content_type or upload.declared_content_type,
            "size_bytes": upload.size_bytes or upload.declared_size_bytes, "rejected_reason": upload.rejected_reason,
            "verified_at": _iso(upload.verified_at) if upload.verified_at else None}


@router.post("", status_code=201)
def create_upload(body: IntentBody, request: Request, applicant: SensitiveApplicant, db: DbSession,
                  now: Now) -> dict[str, object]:
    _storage(request)
    policy = policy_of(request)
    upload = service.create_intent(db, onboarding.mine(db, applicant), body.doc_type, body.content_type,
                                   body.size_bytes, now, policy)
    return {**view(upload), "max_bytes": policy.max_bytes,
            "upload": {"method": "PUT", "path": f"/api/v1/worker/applications/me/uploads/{upload.id}/content",
                       "content_type": upload.declared_content_type, "expires_at": _iso(upload.expires_at)}}


@router.put("/{upload_id}/content")
async def put_content(upload_id: str, request: Request, applicant: SensitiveApplicant, db: DbSession,
                      now: Now) -> dict[str, object]:
    storage, _ = _storage(request)
    upload = service.load_owned(db, onboarding.mine(db, applicant), upload_id)
    max_bytes = policy_of(request).max_bytes
    declared_length = request.headers.get("content-length")
    if declared_length is not None and declared_length.isdigit() and int(declared_length) > max_bytes:
        raise ApiError(ErrorCode.VALIDATION, "The file is too large.",
                       details={"reason": "size_not_allowed", "max_bytes": max_bytes})
    data = await request.body()
    if len(data) > max_bytes:
        raise ApiError(ErrorCode.VALIDATION, "The file is too large.",
                       details={"reason": "size_not_allowed", "max_bytes": max_bytes})
    return view(service.receive_content(db, storage, upload, data, now))


@router.post("/{upload_id}/complete")
def complete_upload(upload_id: str, body: CompleteBody, request: Request, applicant: SensitiveApplicant,
                    db: DbSession, now: Now) -> dict[str, object]:
    storage, encryptor = _storage(request)
    upload = service.load_owned(db, onboarding.mine(db, applicant), upload_id)
    return view(service.complete(db, storage, encryptor, upload, now, policy_of(request), body.sha256))


@router.get("/{upload_id}")
def get_upload(upload_id: str, applicant: SensitiveApplicant, db: DbSession) -> dict[str, object]:
    return view(service.load_owned(db, onboarding.mine(db, applicant), upload_id))
