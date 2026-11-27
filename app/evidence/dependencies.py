"""Phase 2.5B: the configured evidence storage and limits (`create_app`)."""

from typing import Annotated

from fastapi import Depends, Request

from app.evidence.service import EvidenceLimits, storage_unavailable
from app.evidence.storage import EvidenceStorage


def evidence_storage(request: Request) -> EvidenceStorage:
    """`app.state.evidence_storage`; 503 `evidence_storage_unavailable` when
    none is configured (EVIDENCE_STORAGE_PROVIDER=none)."""
    storage = getattr(request.app.state, "evidence_storage", None)
    if storage is None:
        raise storage_unavailable()
    return storage


def evidence_limits(request: Request) -> EvidenceLimits:
    return getattr(request.app.state, "evidence_limits", None) or EvidenceLimits()


AppEvidenceStorage = Annotated[EvidenceStorage, Depends(evidence_storage)]
AppEvidenceLimits = Annotated[EvidenceLimits, Depends(evidence_limits)]
