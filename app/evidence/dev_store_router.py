"""S1-T1 (I-7): the signed-request endpoint of the LOCAL DEVELOPMENT evidence store (`app/evidence/local_dev.py`).

    PUT /api/v1/dev/evidence-store/{token}    the client's signed upload (body = the photo, Content-Type as signed)
    GET /api/v1/dev/evidence-store/{token}    a signed read (inline, private, no-store)

Mounted only with EVIDENCE_STORAGE_PROVIDER=local_dev (which `Settings` refuse in production); loopback clients and a
loopback `Host` only (F4, as the local staff sign-in). The token is the whole authorisation, exactly like a provider's
signed URL: it is checked for its signature, method and expiry; a PUT must carry the signed Content-Type and at most the
signed size. Every refusal is 403 (signature, method, expiry, Content-Type) or 422 `too_large` with nothing written; the token is never logged."""

from fastapi import APIRouter, Request, Response

from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.evidence.local_dev import ROUTE, LocalDevEvidenceStorage, TokenRejected
from app.staff.local_login import LOOPBACK_CLIENTS, loopback_host_header

router = APIRouter(prefix=ROUTE, tags=["dev evidence store"], include_in_schema=False)


def _store(request: Request) -> LocalDevEvidenceStorage:
    store = getattr(request.app.state, "evidence_storage", None)
    if not isinstance(store, LocalDevEvidenceStorage):
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    host = request.client.host if request.client else ""
    if host not in LOOPBACK_CLIENTS or not loopback_host_header(request):
        raise ApiError(ErrorCode.FORBIDDEN, "The local evidence store answers loopback clients only.",
                       details={"reason": "loopback_only"})
    return store


def _refused() -> ApiError:
    return ApiError(ErrorCode.FORBIDDEN, "This signed request is not valid.", details={"reason": "signature_invalid"})


@router.put("/{token}", status_code=201)
async def put_object(token: str, request: Request, now: Now) -> Response:
    store = _store(request)
    try:
        signed = store.verify_token(token, method="PUT", now=now)
    except TokenRejected:
        raise _refused() from None
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != str(signed.get("ct", "")).lower():
        raise ApiError(ErrorCode.FORBIDDEN, "The Content-Type differs from the signed one.",
                       details={"reason": "content_type_mismatch"})
    limit = int(signed.get("mb", 0))
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise ApiError(ErrorCode.VALIDATION, "The upload is larger than allowed.", details={"reason": "too_large"})
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise ApiError(ErrorCode.VALIDATION, "The upload is larger than allowed.",
                           details={"reason": "too_large"})
    store.write(str(signed["k"]), bytes(body), content_type=content_type)
    return Response(status_code=201)


@router.get("/{token}")
def get_object(token: str, request: Request, now: Now) -> Response:
    store = _store(request)
    try:
        signed = store.verify_token(token, method="GET", now=now)
    except TokenRejected:
        raise _refused() from None
    data = store.read(str(signed["k"]), max_bytes=50 * 1024 * 1024)
    if data is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Not found.")
    filename = "".join(c for c in str(signed.get("fn", "evidence.jpg")) if c.isalnum() or c in "._-") or "evidence.jpg"
    return Response(content=data, media_type=str(signed.get("ct") or "application/octet-stream"), headers={
        "Cache-Control": "private, no-store", "Content-Disposition": f'inline; filename="{filename}"',
        "X-Content-Type-Options": "nosniff"})
