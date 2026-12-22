"""T2-M2: Firebase staff identity with a TOTP second factor (contract section 2, E-26/E-27; IAM-STF-001/002).

`FirebaseStaffVerifier.verify(token)` has the `verify(token) -> StaffIdentity` interface of `EntraTokenVerifier`, so
the staff realm (`app.auth.dev_actors.staff_principal`) and every role check work unchanged:

- the Firebase ID token is verified by the Firebase Admin SDK (`verify_id_token`: RS256 against Google's public
  certificates, issuer and audience of STAFF_FIREBASE_PROJECT_ID, expiry; no credential is loaded);
- first factor: `firebase.sign_in_provider == "password"` (staff e-mail sign-in) and the custom claim
  `eh_role == "staff"` (set by an administrator; a customer or partner token is refused);
- second factor: `firebase.sign_in_second_factor == "totp"`; a token without it is `StaffMfaRequired`
  (401 `mfa_required`);
- the staff key is (`firebase:<project>`, uid): `staff_members.entra_tenant_id` / `entra_object_id` hold it, so Firebase
  staff and their grants use the same tables as Entra staff.

Test-only fallback (contract D8): the local Auth emulator has no TOTP (firebase-tools 14.0.0 supports SMS second
factors only). With STAFF_TOTP_FALLBACK_ENABLED (refused by `Settings` outside the local emulator) a staff member signs
in to the emulator with e-mail and password, then exchanges that token plus a 6-digit code from a fixed per-user test
seed for a short 05 session (`app/staff/totp_fallback.py`); `verify` accepts that session as the second factor.

Emulator: the Admin SDK skips signature checks while FIREBASE_AUTH_EMULATOR_HOST is set; `allow_emulator=False`
(production) refuses to construct and to verify while it is set. Nothing from a token is logged or returned."""

from typing import Any
from uuid import uuid4

import firebase_admin
import google.auth.exceptions
import jwt
from firebase_admin import auth as firebase_auth
from firebase_admin import exceptions as firebase_exceptions

from app.auth.entra import StaffAuthUnavailable, StaffCredentialsInvalid, StaffIdentity
from app.auth.firebase_customer_provider import _VerificationOnlyCredential, emulator_configured, EMULATOR_HOST_ENV_VAR

TENANT_PREFIX = "firebase:"
STAFF_ROLE_CLAIM = "eh_role"
STAFF_ROLE = "staff"
FIRST_FACTOR = "password"
SECOND_FACTOR = "totp"


class StaffMfaRequired(StaffCredentialsInvalid):
    """A valid staff sign-in without the TOTP second factor -> 401 `mfa_required`."""


def staff_tenant(project_id: str) -> str:
    return f"{TENANT_PREFIX}{project_id}"


class FirebaseStaffVerifier:
    name = "firebase"
    # T2-M3: the TOTP second factor is always required (no setting can turn it off); `config_check` asserts it.
    requires_second_factor = True

    def __init__(self, project_id: str, *, allow_emulator: bool, totp_fallback: Any = None,
                 revocation_credential: Any = None, password_only: bool = False) -> None:
        project_id = project_id.strip()
        if not project_id:
            raise ValueError("A Firebase project id is required for staff sign-in.")
        if not allow_emulator and emulator_configured():
            raise RuntimeError(f"{EMULATOR_HOST_ENV_VAR} must not be set here: the emulator accepts unsigned tokens.")
        if totp_fallback is not None and not allow_emulator:
            raise ValueError("The test-only TOTP fallback never runs where the emulator is not allowed.")
        if not allow_emulator and revocation_credential is None:
            # T2-M3 (handover 10G): production staff sign-in always checks revocation (disabled / signed-out staff).
            raise ValueError("Production Firebase staff sign-in requires revocation checks (a credential).")
        self.project_id = project_id
        self.tenant_id = staff_tenant(project_id)
        self._allow_emulator = allow_emulator
        self.totp_fallback = totp_fallback
        # UAT only; `Settings` refuses it in production and outside the development project.
        self.password_only = password_only
        self._app = firebase_admin.initialize_app(credential=_VerificationOnlyCredential(),
                                                  options={"projectId": project_id},
                                                  name=f"ecohomely-staff-auth-{uuid4().hex}")
        # T2-M3: with a credential every staff token is verified with `check_revoked=True` (the user record must
        # exist, be enabled and not signed out since the token was issued). The credential is used lazily: nothing
        # is read or connected at start-up.
        self._revocation_app = None if revocation_credential is None else firebase_admin.initialize_app(
            credential=revocation_credential, options={"projectId": project_id},
            name=f"ecohomely-staff-revocation-{uuid4().hex}")

    @property
    def checks_revocation(self) -> bool:
        return self._revocation_app is not None

    def first_factor(self, token: str) -> tuple[StaffIdentity, bool]:
        """The verified staff identity and whether the token carries the TOTP second factor."""
        if not self._allow_emulator and emulator_configured():
            raise StaffAuthUnavailable  # fail closed: never verify against the emulator here
        app = self._revocation_app or self._app
        try:
            claims: dict[str, Any] = firebase_auth.verify_id_token(token, app=app,
                                                                   check_revoked=self._revocation_app is not None)
        except firebase_auth.CertificateFetchError:
            raise StaffAuthUnavailable from None
        except (firebase_auth.InvalidIdTokenError, firebase_auth.UserDisabledError, firebase_auth.UserNotFoundError,
                ValueError):  # includes RevokedIdTokenError / ExpiredIdTokenError (subclasses)
            raise StaffCredentialsInvalid from None
        except firebase_exceptions.FirebaseError:
            raise StaffAuthUnavailable from None
        except google.auth.exceptions.GoogleAuthError:
            raise StaffAuthUnavailable from None
        firebase_claims = claims.get("firebase")
        if not isinstance(firebase_claims, dict) or firebase_claims.get("sign_in_provider") != FIRST_FACTOR:
            raise StaffCredentialsInvalid
        if claims.get(STAFF_ROLE_CLAIM) != STAFF_ROLE:
            raise StaffCredentialsInvalid  # a customer or partner token, or a staff account not yet enabled
        uid = claims.get("uid") or claims.get("sub")
        if not isinstance(uid, str) or not uid:
            raise StaffCredentialsInvalid
        return StaffIdentity(tenant_id=self.tenant_id, object_id=uid), \
            firebase_claims.get("sign_in_second_factor") == SECOND_FACTOR

    def verify(self, token: str) -> StaffIdentity:
        if self.totp_fallback is not None and self.totp_fallback.is_session_token(token):
            return self.totp_fallback.verify_session(token, tenant_id=self.tenant_id)
        identity, second_factor = self.first_factor(token)
        if not second_factor and not self.password_only:
            raise StaffMfaRequired
        return identity


FIREBASE_ISSUER_PREFIX = "https://securetoken.google.com/"
ENTRA_ISSUER_PREFIXES = ("https://login.microsoftonline.com/", "https://sts.windows.net/")


class FirebaseAndEntraStaffVerifier:
    """T2-M3 (handover 10G): Firebase staff sign-in (TOTP) plus Microsoft Entra kept for Instant Ops until S2.

    The token's (unverified) issuer only CHOOSES the verifier; the chosen verifier then verifies everything (signature,
    issuer, audience, expiry, TOTP / scope). An Entra identity counts only for the Instant Ops grants
    (`entra_limited_to_instant_ops`, applied by `app.staff.departments.scoped_principal_roles`)."""

    name = "firebase+entra"
    entra_limited_to_instant_ops = True
    requires_second_factor = True

    def __init__(self, firebase: FirebaseStaffVerifier, entra: Any) -> None:
        self.firebase = firebase
        self.entra = entra

    @property
    def totp_fallback(self) -> Any:
        return self.firebase.totp_fallback

    @property
    def checks_revocation(self) -> bool:
        return self.firebase.checks_revocation

    def verify(self, token: str) -> StaffIdentity:
        if self.firebase.totp_fallback is not None and self.firebase.totp_fallback.is_session_token(token):
            return self.firebase.verify(token)
        try:
            issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError:
            raise StaffCredentialsInvalid from None
        if isinstance(issuer, str) and issuer.startswith(FIREBASE_ISSUER_PREFIX):
            return self.firebase.verify(token)
        if isinstance(issuer, str) and issuer.startswith(ENTRA_ISSUER_PREFIXES):
            return self.entra.verify(token)
        raise StaffCredentialsInvalid
