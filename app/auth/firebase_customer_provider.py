"""Production customer identity: Firebase ID-token verification (Module 55E-1).

`verify` checks a Firebase ID token with the Firebase Admin SDK
(`firebase_admin.auth.verify_id_token`): RS256 signature against Google's
public signing certificates (fetched and cached by the SDK per their HTTP
cache headers — no caching of our own), issuer
`https://securetoken.google.com/<project>`, audience `<project>`, expiry /
issued-at, and a non-empty `sub`. Then, ours, by sign-in kind
(`FIREBASE_ACCEPTED_SIGNIN_KINDS` for the Customer API,
`WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS` for the Worker API; default `phone` only):

- `phone`: `firebase.sign_in_provider == "phone"` (Firebase Phone OTP users)
  and `phone_number` present and E.164.
- `custom` (R1 identity, `00_PROJECT_DOCUMENTATION/R1_IDENTITY_DESIGN.md` §7,
  NEW / RECONSTRUCTED): `firebase.sign_in_provider == "custom"` — a session
  started from a custom token minted by the ECOHOMELY login functions — and
  ALL of: `eh_v == 1`; `eh_role` equal to the role this verifier serves
  (`customer` for the Customer API, `partner` for the Worker API: the role
  check is HERE, never in routes); `eh_phone` E.164; `eh_pv_at` a positive,
  finite number of epoch seconds at most `CLAIM_CLOCK_SKEW_SECONDS` (60) in
  the future (R1-FU1: allows for clock skew). Only the namespaced `eh_*` claims are
  trusted: a `phone_number` on a custom-token session is ignored (it is not
  a Firebase-verified phone there), so a custom token without `eh_phone` is
  refused even when it carries `phone_number`.

Any other sign-in kind (password, anonymous, …), or a kind not accepted by
the configuration, is refused. The identity is the verified UID (`sub`);
the phone is a verified attribute; `method` records the kind.

Revocation (R-4, decided O-5): `verify(token)` uses `check_revoked=False`
(the per-request path: no privileged credential, no Firebase call; the
backend's kill switch is `customers.active` / the worker link). Sensitive
routes (payments, payouts, profile / bank changes) call
`verify(token, check_revoked=True)`: the SDK's own revocation check
(`verify_id_token(..., check_revoked=True)`: the user record must exist, not
be disabled, and the token must be issued after `tokens_valid_after`). That
needs a PRIVILEGED credential (production: Application Default Credentials
of the API's runtime identity, Firebase Authentication read access) and one
Firebase call per request; it runs on a second, separately named Firebase
app. Without a revocation credential configured, a revocation-checked
verification FAILS CLOSED (503), never falls back to the unchecked path —
except where explicitly built with `skip_revocation_checks=True`, which the
constructor allows only outside production (`allow_emulator=True`) and
`create_app` uses only while FIREBASE_CHECK_REVOKED is off (development /
test; `Settings` requires it on in production).

Credentials for the default path: none. Verification needs only the project
id and Google's PUBLIC certificates, so that Firebase app gets a
verification-only credential (anonymous). No service-account key is read,
stored or required.

Failure mapping (see `customers.identity`): every token problem — including
a revoked token, a disabled or deleted user — → `CustomerCredentialsInvalid`
(401); certificate-fetch / transport / credential and any other SDK failure
→ `CustomerAuthUnavailable` (503). No exception text, token or claim is
logged or returned.

Emulator: the Admin SDK skips signature checks when FIREBASE_AUTH_EMULATOR_HOST
is set. `allow_emulator=False` (production) refuses to construct, and
refuses to verify, while that variable is set.
"""

import math
import os
import re
import time
from collections.abc import Iterable
from typing import Any, Literal
from uuid import uuid4

import firebase_admin
import google.auth.credentials
import google.auth.exceptions
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials as firebase_credentials
from firebase_admin import exceptions as firebase_exceptions

from app.customers.identity import (
    CustomerAuthUnavailable, CustomerCredentialsInvalid, VerifiedCustomerIdentity,
)

EMULATOR_HOST_ENV_VAR = "FIREBASE_AUTH_EMULATOR_HOST"
PHONE_SIGN_IN_PROVIDER = "phone"
CUSTOM_SIGN_IN_PROVIDER = "custom"
SIGN_IN_KINDS = (PHONE_SIGN_IN_PROVIDER, CUSTOM_SIGN_IN_PROVIDER)
E164 = re.compile(r"^\+[1-9]\d{7,14}$")

# R1 identity claims (schema version 1), set only by the ECOHOMELY login functions.
CLAIM_SCHEMA_VERSION = 1
CLAIM_VERSION = "eh_v"
CLAIM_ROLE = "eh_role"
CLAIM_PHONE = "eh_phone"
CLAIM_PHONE_VERIFIED_AT = "eh_pv_at"
ROLE_CUSTOMER = "customer"
ROLE_PARTNER = "partner"
# R1-FU1: `eh_pv_at` may be up to this many seconds ahead of this server's clock
# (clock skew between the login function and the API); further ahead is refused.
CLAIM_CLOCK_SKEW_SECONDS = 60
Role = Literal["customer", "partner"]


def emulator_configured() -> bool:
    return bool(os.environ.get(EMULATOR_HOST_ENV_VAR, "").strip())


def accepted_kinds_from(kinds: Iterable[str]) -> frozenset[str]:
    """The accepted sign-in kinds: a non-empty subset of `phone`, `custom`."""
    accepted = frozenset(k.strip() for k in kinds if k.strip())
    if not accepted or not accepted <= set(SIGN_IN_KINDS):
        raise ValueError("Accepted sign-in kinds must be a non-empty subset of: phone, custom.")
    return accepted


class _VerificationOnlyCredential(firebase_credentials.Base):
    """ID-token verification uses public certificates only: no Google
    credential is loaded (Application Default Credentials would be required
    otherwise, merely to construct the SDK's auth client)."""

    def get_credential(self) -> google.auth.credentials.Credentials:
        return google.auth.credentials.AnonymousCredentials()


class FirebaseCustomerIdentityProvider:
    name = "firebase"

    def __init__(self, project_id: str, *, allow_emulator: bool, expected_role: Role = ROLE_CUSTOMER,
                 accepted_kinds: Iterable[str] = (PHONE_SIGN_IN_PROVIDER,),
                 revocation_credential: firebase_credentials.Base | None = None,
                 skip_revocation_checks: bool = False) -> None:
        project_id = project_id.strip()
        if not project_id:
            raise ValueError("A Firebase project id is required.")
        if expected_role not in (ROLE_CUSTOMER, ROLE_PARTNER):
            raise ValueError("The expected role must be customer or partner.")
        if not allow_emulator and emulator_configured():
            raise RuntimeError(f"{EMULATOR_HOST_ENV_VAR} must not be set here: the emulator accepts unsigned tokens.")
        if skip_revocation_checks and (not allow_emulator or revocation_credential is not None):
            # Production (allow_emulator=False) never skips a requested revocation check.
            raise ValueError("Revocation checks may be skipped only outside production and without a credential.")
        self.project_id = project_id
        self.expected_role = expected_role
        self.accepted_kinds = accepted_kinds_from(accepted_kinds)
        self._allow_emulator = allow_emulator
        # Development / test with FIREBASE_CHECK_REVOKED off: a requested check
        # is skipped (the token is still fully verified) instead of 503.
        self._skip_revocation_checks = skip_revocation_checks
        # A private, named Firebase app: never the process-wide default app.
        self._app = firebase_admin.initialize_app(
            credential=_VerificationOnlyCredential(), options={"projectId": project_id},
            name=f"ecohomely-{expected_role}-auth-{uuid4().hex}",
        )
        # R-4: a second private app, only for revocation-checked verification
        # (its credential is used only when a sensitive route asks for it;
        # nothing is loaded or connected here).
        self._revocation_app = None if revocation_credential is None else firebase_admin.initialize_app(
            credential=revocation_credential, options={"projectId": project_id},
            name=f"ecohomely-{expected_role}-auth-revocation-{uuid4().hex}",
        )

    @property
    def checks_revocation(self) -> bool:
        return self._revocation_app is not None

    def verify(self, token: str, *, check_revoked: bool = False) -> VerifiedCustomerIdentity:
        if not self._allow_emulator and emulator_configured():
            raise CustomerAuthUnavailable  # fail closed: never verify against the emulator here
        if check_revoked and self._revocation_app is None:
            if not self._skip_revocation_checks:
                raise CustomerAuthUnavailable  # fail closed: never silently skip a requested revocation check
            check_revoked = False  # development / test only (constructor guard)
        app = self._revocation_app if check_revoked else self._app
        try:
            claims: dict[str, Any] = firebase_auth.verify_id_token(token, app=app, check_revoked=check_revoked)
        except firebase_auth.CertificateFetchError:
            raise CustomerAuthUnavailable from None
        # Includes ExpiredIdTokenError, RevokedIdTokenError and UserDisabledError.
        except (firebase_auth.InvalidIdTokenError, firebase_auth.UserDisabledError, ValueError):
            raise CustomerCredentialsInvalid from None
        except firebase_auth.UserNotFoundError:  # revocation check: the user was deleted
            raise CustomerCredentialsInvalid from None
        except firebase_exceptions.FirebaseError:
            raise CustomerAuthUnavailable from None
        except google.auth.exceptions.GoogleAuthError:  # revocation credential missing / refresh failed
            raise CustomerAuthUnavailable from None
        return _identity_from(claims, expected_role=self.expected_role, accepted_kinds=self.accepted_kinds)


def _identity_from(claims: dict[str, Any], *, expected_role: Role = ROLE_CUSTOMER,
                   accepted_kinds: frozenset[str] = frozenset({PHONE_SIGN_IN_PROVIDER}),
                   now: float | None = None) -> VerifiedCustomerIdentity:
    firebase_claims = claims.get("firebase")
    sign_in_provider = firebase_claims.get("sign_in_provider") if isinstance(firebase_claims, dict) else None
    if sign_in_provider not in accepted_kinds:
        raise CustomerCredentialsInvalid
    uid = claims.get("uid") or claims.get("sub")
    if not isinstance(uid, str) or not uid:
        raise CustomerCredentialsInvalid
    if sign_in_provider == PHONE_SIGN_IN_PROVIDER:
        phone = claims.get("phone_number")
        if not isinstance(phone, str) or not E164.fullmatch(phone):
            raise CustomerCredentialsInvalid
        return VerifiedCustomerIdentity(provider="firebase", subject=uid, phone_number=phone, method="phone")
    # CUSTOM_SIGN_IN_PROVIDER: only our namespaced claims are trusted (R-3).
    version = claims.get(CLAIM_VERSION)
    if type(version) is not int or version != CLAIM_SCHEMA_VERSION:  # noqa: E721 - bool is not a version
        raise CustomerCredentialsInvalid
    if claims.get(CLAIM_ROLE) != expected_role:  # R-2: the role check lives in the verifier
        raise CustomerCredentialsInvalid
    phone = claims.get(CLAIM_PHONE)
    if not isinstance(phone, str) or not E164.fullmatch(phone):
        raise CustomerCredentialsInvalid
    verified_at = claims.get(CLAIM_PHONE_VERIFIED_AT)
    if (isinstance(verified_at, bool) or not isinstance(verified_at, (int, float))
            or not math.isfinite(verified_at) or verified_at <= 0
            or verified_at > (time.time() if now is None else now) + CLAIM_CLOCK_SKEW_SECONDS):
        raise CustomerCredentialsInvalid
    return VerifiedCustomerIdentity(provider="firebase", subject=uid, phone_number=phone, method="custom")
