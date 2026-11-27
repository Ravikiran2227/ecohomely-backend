"""Phase 2: production worker identity (Firebase Phone Authentication).

    Authorization: Bearer <Firebase ID token>
        → WorkerIdentityProvider.verify(token)   "who is this?" (verified UID + phone)
        → workers.auth_subject == UID             the worker Operations linked to that UID
        → AuthenticatedWorker(worker_id, type)    from the DATABASE row, never the request
        → existing ownership checks (unchanged)

The worker id is never taken from a token claim, a header, a path or a body.
An unlinked UID is refused (403 `worker_not_linked`): the backend never links
a worker by phone number — only Operations links a UID, explicitly
(`PUT /operations/workers/{worker_id}/identity`).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, repr=False)
class VerifiedWorkerIdentity:
    """Everything here comes from a verified token."""

    uid: str
    phone_number: str | None

    def __repr__(self) -> str:  # never print a full phone number
        phone = f"…{self.phone_number[-4:]}" if self.phone_number else None
        return f"VerifiedWorkerIdentity(uid={self.uid!r}, phone={phone!r})"


class WorkerCredentialsInvalid(Exception):
    """Malformed, forged, expired, wrong project or sign-in provider → 401."""


class WorkerAuthUnavailable(Exception):
    """Verification could not run (e.g. signing keys unavailable) → 503."""


class WorkerIdentityProvider(Protocol):
    name: str

    def verify(self, token: str, *, check_revoked: bool = False) -> VerifiedWorkerIdentity:
        """`check_revoked=True`: sensitive routes only (R1 identity O-5)."""
        ...


class FirebaseWorkerIdentityProvider:
    """Verifies Firebase ID tokens for the WORKER Firebase project.

    Verification is delegated to the same verification-only Firebase Admin
    path the Customer API uses (`FirebaseCustomerIdentityProvider`: RS256
    signature against Google's public certificates, issuer and audience of
    the project, expiry, the accepted sign-in kinds — `phone` with an E.164
    `phone_number`, and/or the R1 `custom` kind with its `eh_*` claims — and
    a UID), configured with the worker project id and the PARTNER role: a
    custom token minted for a customer (`eh_role == "customer"`) is refused
    here, in the verifier (R1 identity R-2), before any route runs. Only its
    result is reinterpreted here: a UID, never a customer."""

    name = "firebase"

    def __init__(self, project_id: str, *, allow_emulator: bool, verifier: object | None = None,
                 accepted_kinds: Iterable[str] = ("phone",), revocation_credential: object | None = None,
                 skip_revocation_checks: bool = False) -> None:
        if verifier is None:
            from app.auth.firebase_customer_provider import ROLE_PARTNER, FirebaseCustomerIdentityProvider

            verifier = FirebaseCustomerIdentityProvider(
                project_id, allow_emulator=allow_emulator, expected_role=ROLE_PARTNER,
                accepted_kinds=accepted_kinds, revocation_credential=revocation_credential,  # type: ignore[arg-type]
                skip_revocation_checks=skip_revocation_checks)
        self.project_id = project_id.strip()
        self._verifier = verifier

    def verify(self, token: str, *, check_revoked: bool = False) -> VerifiedWorkerIdentity:
        # Imported here: the customer identity module imports the worker
        # dependencies (a module-level import would be circular).
        from app.customers.identity import CustomerAuthUnavailable, CustomerCredentialsInvalid

        try:
            if check_revoked:
                identity = self._verifier.verify(token, check_revoked=True)  # type: ignore[attr-defined]
            else:
                identity = self._verifier.verify(token)  # type: ignore[attr-defined]
        except CustomerCredentialsInvalid:
            raise WorkerCredentialsInvalid from None
        except CustomerAuthUnavailable:
            raise WorkerAuthUnavailable from None
        return VerifiedWorkerIdentity(uid=identity.subject, phone_number=identity.phone_number)
