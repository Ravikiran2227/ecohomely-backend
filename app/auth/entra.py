"""Phase 2: Microsoft Entra ID access-token verification for staff.

Accepts only a v2.0 ACCESS token issued by the configured tenant for THIS
API, for a signed-in user (delegated), and verifies everything itself:

- signature: RS256 only, with a key from the tenant's published JWKS
  (`https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys`),
  selected by the token's `kid`; `alg: none`, HS*, unknown keys → refused;
- `iss` == `https://login.microsoftonline.com/<tenant>/v2.0`;
- `tid` == the configured tenant (a token from another tenant is refused even
  if a multi-tenant app issued it);
- `aud` == the configured API audience;
- `exp`, `nbf`, `iat` (60 s clock skew), `ver == "2.0"`;
- `oid` (the user's immutable object id) present;
- `scp` (delegated scopes) contains the configured scope — app-only (client
  credentials) tokens have no `scp` and are refused.

Roles are NOT read from the token (`roles`, `groups`, `wids` are ignored):
authorization comes from the backend's own staff grants. Nothing from a token
is logged or returned; every problem is the same 401, and only a failure to
fetch the signing keys is 503.

No secret is involved: the tenant id, audience and scope are public
identifiers, and verification uses the tenant's public keys.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError

AUTHORITY = "https://login.microsoftonline.com"
ALGORITHMS = ["RS256"]
LEEWAY_SECONDS = 60


@dataclass(frozen=True)
class StaffIdentity:
    """A verified Entra user. Everything here comes from the verified token."""

    tenant_id: str
    object_id: str


class StaffCredentialsInvalid(Exception):
    """The token is not acceptable for any reason → 401."""


class StaffAuthUnavailable(Exception):
    """The signing keys could not be obtained → 503 (the token was not judged)."""


# Returns the public key for a token's header (`kid`), or raises
# StaffCredentialsInvalid (unknown key) / StaffAuthUnavailable (fetch failed).
KeyResolver = Callable[[str], Any]


def _jwks_key_resolver(jwks_uri: str) -> KeyResolver:
    client = PyJWKClient(jwks_uri, cache_keys=True, lifespan=3600, timeout=10)
    lock = threading.Lock()

    def resolve(token: str) -> Any:
        try:
            with lock:
                return client.get_signing_key_from_jwt(token).key
        except PyJWKClientConnectionError:
            raise StaffAuthUnavailable from None
        except (PyJWKClientError, jwt.PyJWTError):  # unknown kid, malformed header
            raise StaffCredentialsInvalid from None

    return resolve


class EntraTokenVerifier:
    name = "entra"

    def __init__(self, tenant_id: str, audience: str, required_scope: str, *,
                 key_resolver: KeyResolver | None = None) -> None:
        tenant_id, audience, required_scope = tenant_id.strip(), audience.strip(), required_scope.strip()
        if not (tenant_id and audience and required_scope):
            raise ValueError("Entra tenant id, API audience and required scope are all required.")
        self.tenant_id = tenant_id
        self.audience = audience
        self.required_scope = required_scope
        self.issuer = f"{AUTHORITY}/{tenant_id}/v2.0"
        self._resolve_key = key_resolver or _jwks_key_resolver(f"{AUTHORITY}/{tenant_id}/discovery/v2.0/keys")

    def verify(self, token: str) -> StaffIdentity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise StaffCredentialsInvalid from None
        if header.get("alg") not in ALGORITHMS or not header.get("kid"):
            raise StaffCredentialsInvalid
        key = self._resolve_key(token)
        try:
            claims: dict[str, Any] = jwt.decode(
                token, key=key, algorithms=ALGORITHMS, audience=self.audience, issuer=self.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "nbf", "iat", "iss", "aud", "tid", "oid", "ver"],
                         "verify_signature": True, "verify_exp": True, "verify_nbf": True,
                         "verify_iat": True, "verify_aud": True, "verify_iss": True},
            )
        except jwt.PyJWTError:
            raise StaffCredentialsInvalid from None
        return self._identity(claims)

    def _identity(self, claims: dict[str, Any]) -> StaffIdentity:
        if claims.get("ver") != "2.0" or claims.get("tid") != self.tenant_id:
            raise StaffCredentialsInvalid
        object_id = claims.get("oid")
        if not isinstance(object_id, str) or not object_id.strip():
            raise StaffCredentialsInvalid
        scopes = claims.get("scp")
        if not isinstance(scopes, str) or self.required_scope not in scopes.split():
            raise StaffCredentialsInvalid  # also refuses app-only tokens (no `scp`)
        return StaffIdentity(tenant_id=self.tenant_id, object_id=object_id)
