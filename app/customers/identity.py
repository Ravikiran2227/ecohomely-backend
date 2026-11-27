"""Customer identity seam (Module 55E-1).

The customer API (`/api/v1/customer/...`) authenticates through ONE
pluggable `CustomerIdentityProvider`, chosen at startup (`create_app`):

    Authorization: Bearer <token>
        → provider.verify(token)       authentication: "who is this?"
        → VerifiedCustomerIdentity     provider + subject (+ verified phone)
        → resolve_customer(db, ...)    identity → internal `Customer`
        → existing ownership checks    authorization (`service.customer_jobs`,
                                       `service.owned_job`) — unchanged

- `dev` (`app/auth/dev_customer_provider.py`): the Module 54
  `dev-customer-account:<customer_id>` principal, exactly as before. Its
  subject IS the internal customer id. Development/test only — never
  constructed in production (`Settings`, `create_app`).
- `firebase` (`app/auth/firebase_customer_provider.py`): a verified Firebase
  ID token. Its subject is the Firebase UID — the stable identity of the
  Firebase Auth user; the phone number is a verified attribute, not the
  identity. Module 55E-2 maps UID → internal customer
  (`customers.auth_provider` + `auth_subject`, `session_service`): the
  customer routes resolve an already-mapped UID; an unmapped UID answers
  401 "No customer account matches this identity." until the app creates
  the account through `POST /api/v1/customer/session`. Nothing but that
  endpoint ever creates a customer, and the phone never links one.

Providers know nothing about customers, jobs, workers or ownership; they
raise the three exceptions below and never see a request body.
"""

from dataclasses import dataclass
from typing import Annotated, Literal, Protocol

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.errors import ApiError, ErrorCode
from app.customers import service, session_service
from app.customers.models import Customer
from app.workers.dependencies import DbSession

_bearer = HTTPBearer(auto_error=False)
_CHALLENGE = {"WWW-Authenticate": "Bearer"}

ProviderName = Literal["dev", "firebase"]
SignInMethod = Literal["phone", "custom"]


@dataclass(frozen=True, repr=False)
class VerifiedCustomerIdentity:
    """Who the bearer of a verified token is. Everything here comes from the
    verified token, never from the request."""

    provider: ProviderName
    # firebase: the Firebase UID; dev: the customer account id.
    subject: str
    # firebase: the verified phone (E.164) — the token's `phone_number` for
    # a `phone` sign-in, its `eh_phone` claim for a `custom` sign-in; dev: None.
    phone_number: str | None = None
    # R1 identity: how the Firebase session was started (`phone` OTP or an
    # ECOHOMELY `custom` token). Not meaningful for `dev` (left `phone`).
    method: SignInMethod = "phone"

    def __repr__(self) -> str:  # never print a full phone number
        phone = f"…{self.phone_number[-4:]}" if self.phone_number else None
        return (f"VerifiedCustomerIdentity(provider={self.provider!r}, subject={self.subject!r}, phone={phone!r}, "
                f"method={self.method!r})")


class CustomerCredentialsInvalid(Exception):
    """The token is not acceptable (malformed, forged, expired, wrong project
    or provider, missing claims). → 401."""


class CustomerCredentialsForbidden(Exception):
    """A recognised credential that may not use the customer API (e.g. a
    dev worker or operations token). → 403 with this message."""


class CustomerAuthUnavailable(Exception):
    """Verification could not run (e.g. Google's signing keys could not be
    fetched). → 503, never 401: the credential was not judged."""


class CustomerIdentityProvider(Protocol):
    name: ProviderName

    def verify(self, token: str, *, check_revoked: bool = False) -> VerifiedCustomerIdentity:
        """The verified identity, or one of the three exceptions above.
        `check_revoked=True` (sensitive routes, R1 identity O-5): also refuse
        a revoked session or a disabled / deleted user, and fail closed (503)
        when the check cannot run."""
        ...


def get_customer_identity_provider(request: Request) -> CustomerIdentityProvider | None:
    return request.app.state.customer_identity_provider


def _verified_identity(credentials: HTTPAuthorizationCredentials | None, provider: CustomerIdentityProvider | None,
                       *, check_revoked: bool) -> VerifiedCustomerIdentity:
    if provider is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Customer authentication is not configured.")
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    try:
        if check_revoked:
            return provider.verify(credentials.credentials, check_revoked=True)
        return provider.verify(credentials.credentials)
    except CustomerCredentialsInvalid:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE) from None
    except CustomerCredentialsForbidden as forbidden:
        raise ApiError(ErrorCode.FORBIDDEN, str(forbidden)) from None
    except CustomerAuthUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "Customer authentication is temporarily unavailable.") from None


def get_customer_identity(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    provider: Annotated[CustomerIdentityProvider | None, Depends(get_customer_identity_provider)],
) -> VerifiedCustomerIdentity:
    """401 without / with an unacceptable bearer token, 403 for a recognised
    non-customer credential, 503 when verification cannot run. Messages are
    fixed: no token or provider detail is ever echoed."""
    return _verified_identity(credentials, provider, check_revoked=False)


def get_revocation_checked_customer_identity(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    provider: Annotated[CustomerIdentityProvider | None, Depends(get_customer_identity_provider)],
) -> VerifiedCustomerIdentity:
    """R1 identity (O-5): as `get_customer_identity`, plus the provider's
    revocation check — for SENSITIVE routes only (payments, payouts,
    profile / bank changes). A revoked session or a disabled / deleted
    Firebase user is 401; a check that cannot run is 503 (fail closed)."""
    return _verified_identity(credentials, provider, check_revoked=True)


CurrentCustomerIdentity = Annotated[VerifiedCustomerIdentity, Depends(get_customer_identity)]
RevocationCheckedCustomerIdentity = Annotated[VerifiedCustomerIdentity,
                                              Depends(get_revocation_checked_customer_identity)]


def resolve_customer(db: DbSession, identity: VerifiedCustomerIdentity) -> Customer:
    """Identity → the internal customer: 401 when none matches, 403 when it
    is inactive (`service.load_active_customer`, Module 54). Read-only: a
    Firebase UID resolves only through its existing mapping (Module 55E-2)."""
    if identity.provider == "dev":
        return service.load_active_customer(db, identity.subject)
    mapped = session_service.mapped_customer(db, identity)
    if mapped is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "No customer account matches this identity.")
    return service.load_active_customer(db, mapped.id)


def get_current_customer(identity: CurrentCustomerIdentity, db: DbSession) -> Customer:
    return resolve_customer(db, identity)


CurrentCustomer = Annotated[Customer, Depends(get_current_customer)]


def get_sensitive_customer(identity: RevocationCheckedCustomerIdentity, db: DbSession) -> Customer:
    return resolve_customer(db, identity)


# R1 identity (O-5): the customer of a SENSITIVE route (payments, payouts,
# profile / bank changes) — the same resolution, on a revocation-checked identity.
SensitiveCustomer = Annotated[Customer, Depends(get_sensitive_customer)]
