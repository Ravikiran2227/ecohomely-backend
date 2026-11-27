"""Phase 2.4C: the app's evidence verifier for quality decisions; Phase
2.5B: whether every job (not only re-cleans) needs verifiable evidence."""

from typing import Annotated

from fastapi import Depends, Request

from app.reclean.evidence import EvidenceVerifier, NoEvidenceStore


def evidence_verifier(request: Request) -> EvidenceVerifier:
    """`app.state.evidence_verifier` (set by `create_app`); the verify-nothing
    default when none is set."""
    return getattr(request.app.state, "evidence_verifier", None) or NoEvidenceStore()


def evidence_required_for_all_jobs(request: Request) -> bool:
    """`EVIDENCE_STORAGE_REQUIRED` (U7). False when no settings are attached.

    Phase 2.9A, defence in depth: always true with APP_ENV=production, which
    already refuses to start with the setting off (`Settings`, `create_app`)."""
    settings = getattr(request.app.state, "settings", None)
    if getattr(settings, "app_env", None) == "production":
        return True
    return bool(getattr(settings, "evidence_storage_required", False))


AppEvidenceVerifier = Annotated[EvidenceVerifier, Depends(evidence_verifier)]
EvidenceRequiredForAllJobs = Annotated[bool, Depends(evidence_required_for_all_jobs)]
