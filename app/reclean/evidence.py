"""Phase 2.4C: the evidence gate of a quality pass (D1-D4); Phase 2.5B:
backed by persisted evidence.

A follow-up re-clean job may PASS quality review only when every evidence
item it submitted is verifiable real evidence. The check runs at the pass
boundary (`app/jobs/completion.record_quality_decision`), before anything is
written; a fail is always allowed. First visits are gated too only when
`EVIDENCE_STORAGE_REQUIRED` is on (Phase 2.5B, U7; off by default and not
yet mandatory in production — Phase 2.5F).

Two layers, both required:

- a placeholder reference (`mock://...`) is never valid evidence, whatever
  verifier is configured (D4) — no setting, environment or injected
  verifier can weaken this;
- an `EvidenceVerifier` decides about everything else. `NoEvidenceStore`
  (the default without evidence storage) verifies nothing;
  `app.evidence.verifier.PersistedEvidenceVerifier` (configured whenever an
  evidence storage adapter is) accepts only server-verified uploads whose
  stored bytes still match their recorded hash.

A verifier may raise `EvidenceStorageUnavailable`: the gate then fails closed
with 503 `evidence_storage_unavailable` and the caller writes nothing.

`verifies_real_evidence` tells startup whether a verifier can verify real
evidence: with APP_ENV=production, `create_app` refuses to enable the
re-clean workflow with a verifier that cannot (U9)."""

from collections.abc import Sequence
from typing import Protocol

from app.core.errors import ApiError, ErrorCode
from app.evidence.storage import EvidenceStorageUnavailable
from app.jobs.completion_models import JobEvidence

PLACEHOLDER_SCHEMES = ("mock://",)


class EvidenceVerifier(Protocol):
    # True only for a verifier backed by real evidence storage.
    verifies_real_evidence: bool

    def is_verifiable(self, evidence: JobEvidence) -> bool:
        """Whether this stored evidence item is real, verifiable evidence."""
        ...


class NoEvidenceStore:
    """The default: no evidence storage exists, so nothing is verifiable."""

    verifies_real_evidence = False

    def is_verifiable(self, evidence: JobEvidence) -> bool:
        return False


def is_placeholder(reference: str) -> bool:
    return reference.strip().lower().startswith(PLACEHOLDER_SCHEMES)


def require_verifiable_evidence(evidence: Sequence[JobEvidence], verifier: EvidenceVerifier) -> None:
    """409 `evidence_not_verifiable` (nothing written by the caller) unless
    there is evidence and every item is a non-placeholder the verifier
    accepts; 503 `evidence_storage_unavailable` if the verifier cannot reach
    storage."""
    try:
        unverifiable = [row.id for row in evidence
                        if is_placeholder(row.reference) or not verifier.is_verifiable(row)]
    except EvidenceStorageUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "Evidence storage is unavailable; the evidence cannot be verified.",
                       details={"reason": "evidence_storage_unavailable"}) from None
    if not evidence or unverifiable:
        raise ApiError(ErrorCode.CONFLICT, "This job can pass quality review only with verifiable evidence.",
                       details={"reason": "evidence_not_verifiable", "unverifiable_evidence_ids": unverifiable})
