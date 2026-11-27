"""FastAPI dependencies for the authenticated worker.

- `get_current_worker` -> 401 `unauthorized` without a valid bearer token,
  503 `unavailable` if no auth provider is configured.
- `require_workforce_type(...)` -> 403 `forbidden` for other workforce types.
- `ensure_worker_owns(...)` -> 403 `forbidden` when a resource belongs to
  another worker (the ownership rule from the Worker API contract).
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.identity import AuthenticatedWorker, AuthProvider, WorkforceType
from app.auth.worker_identity import WorkerAuthUnavailable, WorkerCredentialsInvalid, WorkerIdentityProvider
from app.core.errors import ApiError, ErrorCode
from app.db.session import get_db

_bearer = HTTPBearer(auto_error=False)
_CHALLENGE = {"WWW-Authenticate": "Bearer"}

# Phase 2: a verified Firebase identity that Operations has not linked to a worker.
WORKER_NOT_LINKED = "worker_not_linked"


def get_auth_provider(request: Request) -> AuthProvider | None:
    return request.app.state.auth_provider


def get_worker_identity_provider(request: Request) -> WorkerIdentityProvider | None:
    return getattr(request.app.state, "worker_identity_provider", None)


def get_current_worker(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    provider: Annotated[AuthProvider | None, Depends(get_auth_provider)],
    identity_provider: Annotated[WorkerIdentityProvider | None, Depends(get_worker_identity_provider)],
    db: Annotated[Session, Depends(get_db, scope="function")],  # the same request session as `DbSession`
) -> AuthenticatedWorker:
    """Phase 2: with a Firebase worker identity provider (production), the
    worker is the one Operations linked to the token's verified UID; the
    unsigned dev token is then never accepted. Otherwise the development
    token provider (dev auth only), unchanged."""
    if identity_provider is not None:
        return _linked_worker(credentials, identity_provider, db)
    if provider is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Authentication is not configured.")
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    worker = provider.authenticate(credentials.credentials)
    if worker is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE)
    return worker


def _linked_worker(credentials: HTTPAuthorizationCredentials | None, provider: WorkerIdentityProvider,
                   db: Session) -> AuthenticatedWorker:
    """401 without / with an unacceptable token (never echoed), 503 when
    verification cannot run, 403 `worker_not_linked` for a verified identity
    no worker is linked to. An inactive linked worker is refused later by
    `get_current_worker_record` (403), as before."""
    from app.workers.models import WORKER_AUTH_PROVIDER_FIREBASE, Worker

    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    try:
        identity = provider.verify(credentials.credentials)
    except WorkerCredentialsInvalid:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE) from None
    except WorkerAuthUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "Worker authentication is temporarily unavailable.") from None
    worker = db.scalar(select(Worker).where(Worker.auth_provider == WORKER_AUTH_PROVIDER_FIREBASE,
                                            Worker.auth_subject == identity.uid))
    if worker is None:
        raise ApiError(ErrorCode.FORBIDDEN, "This sign-in is not linked to a worker account. Contact Operations.",
                       details={"reason": WORKER_NOT_LINKED})
    return AuthenticatedWorker(worker_id=worker.id, workforce_type=WorkforceType(worker.workforce_type))


CurrentWorker = Annotated[AuthenticatedWorker, Depends(get_current_worker)]


def require_workforce_type(*allowed: WorkforceType) -> Callable[..., AuthenticatedWorker]:
    def dependency(worker: CurrentWorker) -> AuthenticatedWorker:
        if worker.workforce_type not in allowed:
            raise ApiError(ErrorCode.FORBIDDEN, "Not permitted for this workforce type.")
        return worker

    return dependency


def ensure_worker_owns(worker: AuthenticatedWorker, owner_worker_id: str) -> None:
    if worker.worker_id != owner_worker_id:
        raise ApiError(ErrorCode.FORBIDDEN, "This resource belongs to another worker.")
