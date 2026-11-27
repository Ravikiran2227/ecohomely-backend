"""Phase 2: `EntraTokenVerifier` — every claim and signature rule.

Locally generated RSA keys, no network and no Microsoft tenant (the one test
of the real JWKS client uses 127.0.0.1 port 1, where nothing listens)."""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives import serialization

from app.auth.entra import EntraTokenVerifier, StaffAuthUnavailable, StaffCredentialsInvalid, StaffIdentity, _jwks_key_resolver
from tests.production_auth import (
    AUDIENCE, OTHER_TENANT, SCOPE, TENANT, _SIGNING_KEY, entra_token, other_key, unavailable_key_resolver, verifier,
)


def _now() -> datetime:
    # At token-creation time, not import time: a long suite would otherwise
    # make a "not yet valid" token valid before this test runs.
    return datetime.now(UTC)


def test_a_valid_staff_token_yields_the_tenant_and_object_id() -> None:
    assert verifier().verify(entra_token("oid-1")) == StaffIdentity(tenant_id=TENANT, object_id="oid-1")


def test_the_required_scope_may_be_one_of_several() -> None:
    assert verifier().verify(entra_token("oid-1", scp=f"User.Read {SCOPE} openid")).object_id == "oid-1"


@pytest.mark.parametrize(("label", "token"), [
    ("expired", lambda: entra_token("o", exp=int((_now() - timedelta(minutes=5)).timestamp()))),
    ("not yet valid", lambda: entra_token("o", nbf=int((_now() + timedelta(minutes=10)).timestamp()))),
    ("wrong audience", lambda: entra_token("o", aud="api://another-api")),
    ("another tenant's issuer", lambda: entra_token("o", iss=f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0",
                                                    tid=OTHER_TENANT)),
    ("tenant id mismatch", lambda: entra_token("o", tid=OTHER_TENANT)),
    ("v1.0 issuer", lambda: entra_token("o", iss=f"https://sts.windows.net/{TENANT}/")),
    ("v1.0 token", lambda: entra_token("o", ver="1.0")),
    ("no object id", lambda: entra_token("o", drop=("oid",))),
    ("empty object id", lambda: entra_token(" ")),
    ("no scope: app-only token", lambda: entra_token("o", drop=("scp",), roles=["operations"])),
    ("scope without the required one", lambda: entra_token("o", scp="User.Read openid")),
    ("scope substring only", lambda: entra_token("o", scp=f"{SCOPE}_extra")),
    ("no exp", lambda: entra_token("o", drop=("exp",))),
    ("no tenant id", lambda: entra_token("o", drop=("tid",))),
    ("signed with a foreign key", lambda: entra_token("o", key=other_key())),
    ("unknown key id", lambda: entra_token("o", headers={"kid": "someone-else"})),
    ("no key id", lambda: jwt.encode({"oid": "o"}, _SIGNING_KEY, algorithm="RS256")),
    ("garbage", lambda: "not-a-jwt"),
    ("dev operations token", lambda: "dev-operations:ops-1"),
    ("empty", lambda: ""),
])
def test_unacceptable_tokens_are_refused(label: str, token) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(StaffCredentialsInvalid):
        verifier().verify(token())


def test_alg_none_is_refused() -> None:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": "test-key-1"}).encode()).rstrip(b"=")
    claims = jwt.decode(entra_token("o"), options={"verify_signature": False})
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    with pytest.raises(StaffCredentialsInvalid):
        verifier().verify(f"{header.decode()}.{payload.decode()}.")


def test_hs256_signed_with_the_public_key_is_refused() -> None:
    """The algorithm-confusion attack: an HMAC token keyed with the public key."""
    public_pem = _SIGNING_KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    claims = jwt.decode(entra_token("o"), options={"verify_signature": False})

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    # Built by hand: PyJWT itself refuses to HMAC-sign with an asymmetric key.
    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'kid': 'test-key-1', 'typ': 'JWT'}).encode())}." \
                    f"{b64(json.dumps(claims).encode())}"
    signature = hmac.new(public_pem, signing_input.encode(), hashlib.sha256).digest()
    forged = f"{signing_input}.{b64(signature)}"
    with pytest.raises(StaffCredentialsInvalid):
        verifier().verify(forged)


def test_roles_in_the_token_are_not_returned() -> None:
    identity = verifier().verify(entra_token("oid-1", roles=["operations", "quality_reviewer"], wids=["x"]))
    assert identity == StaffIdentity(tenant_id=TENANT, object_id="oid-1")  # identity only; no roles


def test_unavailable_signing_keys_are_503_not_401() -> None:
    with pytest.raises(StaffAuthUnavailable):
        verifier(unavailable_key_resolver).verify(entra_token("o"))


def test_the_real_jwks_client_maps_a_fetch_failure_to_unavailable() -> None:
    resolve = _jwks_key_resolver("http://127.0.0.1:1/discovery/v2.0/keys")  # nothing listens on port 1
    with pytest.raises(StaffAuthUnavailable):
        resolve(entra_token("o"))


@pytest.mark.parametrize("missing", ["tenant", "audience", "scope"])
def test_the_verifier_needs_all_three_identifiers(missing: str) -> None:
    values = {"tenant": TENANT, "audience": AUDIENCE, "scope": SCOPE, missing: " "}
    with pytest.raises(ValueError):
        EntraTokenVerifier(values["tenant"], values["audience"], values["scope"])


def test_issuer_and_keys_are_derived_from_the_tenant() -> None:
    v = EntraTokenVerifier(TENANT, AUDIENCE, SCOPE, key_resolver=lambda token: None)
    assert v.issuer == f"https://login.microsoftonline.com/{TENANT}/v2.0"
