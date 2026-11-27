"""T-M2b (contract E-56): `GET /customer/professional-photos/{upload_id}?exp=&sig=` serves the partner's verified KYC photo
to whoever holds the signed URL (the customer app's image view), for 300 s. No bearer token: the signature is the
authorisation. An invalid, expired or tampered URL is 404 (never says which); only a verified `photo` upload is served."""

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.customers import photo_urls
from app.kyc import service as kyc
from app.kyc.models import KycUpload
from app.workers.dependencies import DbSession

router = APIRouter(prefix="/customer/professional-photos", tags=["customer"])


@router.get("/{upload_id}")
def professional_photo(upload_id: str, request: Request, db: DbSession, now: Now,
                       exp: Annotated[int, Query()], sig: Annotated[str, Query(min_length=1, max_length=128)]) -> Response:
    storage = getattr(request.app.state, "kyc_storage", None)
    encryptor = getattr(request.app.state, "kyc_encryptor", None)
    upload = db.get(KycUpload, upload_id)
    if (storage is None or encryptor is None or not photo_urls.valid(upload_id, exp, sig, now) or upload is None
            or upload.doc_type != "photo"):
        raise ApiError(ErrorCode.NOT_FOUND, "Photo not found.")
    data = kyc.read_file(storage, encryptor, upload, max_bytes=request.app.state.settings.kyc_upload_max_bytes)
    return Response(content=data, media_type=upload.content_type or "image/jpeg",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
