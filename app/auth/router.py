from fastapi import APIRouter

from app.auth.dependencies import CurrentWorker
from app.auth.identity import AuthenticatedWorker

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me", response_model=AuthenticatedWorker)
def read_current_worker(worker: CurrentWorker) -> AuthenticatedWorker:
    """Identity of the authenticated worker (contract: session boundary)."""
    return worker
