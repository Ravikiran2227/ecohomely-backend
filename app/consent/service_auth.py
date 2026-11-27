"""T2-M1: the service realm for `/internal/...` routes (contract section 2 "Functions", ADR-28; E-130).

`INTERNAL_SERVICE_AUTH_PROVIDER`:
- `none` (default): no internal routes are mounted.
- `google`: a Google-signed OIDC identity token of a service account (what Cloud Functions / Cloud Run send with
  `Authorization: Bearer`). Verified here: RS256 with a key from Google's published JWKS selected by `kid`;
  `iss` accounts.google.com; `aud` exactly INTERNAL_SERVICE_AUDIENCE; `exp`/`iat` (60 s skew); `email_verified`
  true and `email` in INTERNAL_SERVICE_ALLOWED_EMAILS. Every problem is the same 401; only a failure to fetch the
  keys is 503. No secret is involved (public keys, public identifiers).
- `dev`: the unsigned `dev-service:<name>` token for the local Functions emulator. Refused by `Settings` in
  production; never mounted there.

Nothing from a token is logged or returned."""

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError

from app.core.errors import ApiError, ErrorCode

GOOGLE_JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
ALGORITHMS = ["RS256"]
LEEWAY_SECONDS = 60
DEV_TOKEN = re.compile(r"^dev-service:(?P<name>[A-Za-z0-9_.-]{1,64})$")
_CHALLENGE = {"WWW-Authenticate": "Bearer"}
_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class ServiceIdentity:
    name: str  # the service account e-mail (google) or the dev name


class ServiceCredentialsInvalid(Exception):
    """→ 401."""


class ServiceAuthUnavailable(Exception):
    """The signing keys could not be fetched → 503."""


KeyResolver = Callable[[str], Any]


def _jwks_key_resolver(uri: str) -> KeyResolver:
    client = PyJWKClient(uri, cache_keys=True, lifespan=3600, timeout=10)  # no request until the first token
    lock = threading.Lock()

    def resolve(token: str) -> Any:
        try:
            with lock:
                return client.get_signing_key_from_jwt(token).key
        except PyJWKClientConnectionError:
            raise ServiceAuthUnavailable from None
        except (PyJWKClientError, jwt.PyJWTError):
            raise ServiceCredentialsInvalid from None

    return resolve


class GoogleServiceTokenVerifier:
    name = "google"

    def __init__(self, audience: str, allowed_emails: frozenset[str], *, key_resolver: KeyResolver | None = None) -> None:
        audience = audience.strip()
        allowed = frozenset(e.strip().lower() for e in allowed_emails if e.strip())
        if not audience or not allowed:
            raise ValueError("An internal service audience and at least one allowed service account are required.")
        self.audience = audience
        self.allowed_emails = allowed
        self._resolve_key = key_resolver or _jwks_key_resolver(GOOGLE_JWKS_URI)

    def verify(self, token: str) -> ServiceIdentity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise ServiceCredentialsInvalid from None
        if header.get("alg") not in ALGORITHMS or not header.get("kid"):
            raise ServiceCredentialsInvalid
        key = self._resolve_key(token)
        try:
            claims: dict[str, Any] = jwt.decode(
                token, key=key, algorithms=ALGORITHMS, audience=self.audience, leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "email"], "verify_signature": True,
                         "verify_exp": True, "verify_iat": True, "verify_aud": True})
        except jwt.PyJWTError:
            raise ServiceCredentialsInvalid from None
        if claims.get("iss") not in GOOGLE_ISSUERS or claims.get("email_verified") is not True:
            raise ServiceCredentialsInvalid
        email = claims.get("email")
        if not isinstance(email, str) or email.strip().lower() not in self.allowed_emails:
            raise ServiceCredentialsInvalid
        return ServiceIdentity(name=email.strip().lower())


class DevServiceTokenVerifier:
    """Development / test only (the Functions emulator on loopback)."""

    name = "dev"

    def verify(self, token: str) -> ServiceIdentity:
        match = DEV_TOKEN.match(token)
        if match is None:
            raise ServiceCredentialsInvalid
        return ServiceIdentity(name=f"dev:{match['name']}")


def build_internal_service_verifier(settings: Any) -> GoogleServiceTokenVerifier | DevServiceTokenVerifier | None:
    provider = getattr(settings, "internal_service_auth_provider", "none")
    if provider == "google":
        emails = frozenset(e for e in (settings.internal_service_allowed_emails or "").split(","))
        return GoogleServiceTokenVerifier(settings.internal_service_audience or "", emails)
    if provider == "dev":
        if settings.app_env == "production":  # defence in depth: Settings refuses it first
            raise RuntimeError("INTERNAL_SERVICE_AUTH_PROVIDER=dev may not run when APP_ENV=production.")
        return DevServiceTokenVerifier()
    return None


def require_internal_service(request: Request,
                             credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
                             ) -> ServiceIdentity:
    verifier = getattr(request.app.state, "internal_service_verifier", None)
    if verifier is None:
        raise ApiError(ErrorCode.UNAVAILABLE, "Internal service authentication is not configured.")
    if credentials is None:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Authentication required.", headers=_CHALLENGE)
    try:
        return verifier.verify(credentials.credentials)
    except ServiceCredentialsInvalid:
        raise ApiError(ErrorCode.UNAUTHORIZED, "Invalid or expired credentials.", headers=_CHALLENGE) from None
    except ServiceAuthUnavailable:
        raise ApiError(ErrorCode.UNAVAILABLE, "Internal service authentication is temporarily unavailable.") from None


InternalService = Annotated[ServiceIdentity, Depends(require_internal_service)]
