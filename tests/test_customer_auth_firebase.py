"""Module 55E-1: the Firebase ID-token adapter, verified by the REAL Firebase
Admin SDK (`firebase_admin.auth.verify_id_token`) — no live Firebase and no
credentials. Tokens are signed here with a locally generated RSA key; only
the download of Google's public signing certificates is replaced (by the
matching public key, or by a transport failure)."""

import time
from collections.abc import Iterator
from typing import Any

import google.auth.exceptions
import google.oauth2.id_token
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import crypt, jwt

from app.auth.firebase_customer_provider import (
    CLAIM_CLOCK_SKEW_SECONDS, EMULATOR_HOST_ENV_VAR, FirebaseCustomerIdentityProvider, _identity_from,
    _VerificationOnlyCredential,
)
from app.customers.identity import CustomerAuthUnavailable, CustomerCredentialsInvalid, VerifiedCustomerIdentity

PROJECT = "ecohomely-m55e1-test"
KID = "test-key-1"
UID = "firebase-uid-0001"
PHONE = "+919876501234"


def _key() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
    public_pem = key.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private_pem, public_pem


SIGNING_KEY, PUBLIC_KEY = _key()
OTHER_SIGNING_KEY, _ = _key()


def _token(*, key: str = SIGNING_KEY, kid: str = KID, drop: tuple[str, ...] = (), **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": f"https://securetoken.google.com/{PROJECT}",
        "aud": PROJECT,
        "auth_time": now - 60,
        "user_id": UID,
        "sub": UID,
        "iat": now - 60,
        "exp": now + 3600,
        "phone_number": PHONE,
        "firebase": {"identities": {"phone": [PHONE]}, "sign_in_provider": "phone"},
    }
    claims.update(overrides)
    for name in drop:
        claims.pop(name, None)
    return jwt.encode(crypt.RSASigner.from_string(key, key_id=kid), claims).decode()


def _custom_token(*, drop: tuple[str, ...] = (), **overrides: Any) -> str:
    """R1 identity: the ID token of a session started from an ECOHOMELY custom
    token (`sign_in_provider == "custom"`, the `eh_*` claims, no Firebase
    `phone_number`)."""
    claims: dict[str, Any] = {
        "firebase": {"identities": {}, "sign_in_provider": "custom"},
        "eh_v": 1, "eh_role": "customer", "eh_phone": PHONE, "eh_pv_at": int(time.time()) - 30,
        "eh_dev": "device-0001", "eh_amr": "otp",
    }
    claims.update(overrides)
    return _token(drop=("phone_number", *drop), **claims)


@pytest.fixture(autouse=True)
def _no_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)


@pytest.fixture
def certs(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Google's certificate endpoint, served locally: our public key under KID."""
    fetched: list[str] = []

    def fetch(_request: Any, url: str) -> dict[str, str]:
        fetched.append(url)
        return {KID: PUBLIC_KEY}

    monkeypatch.setattr(google.oauth2.id_token, "_fetch_certs", fetch)
    yield fetched


@pytest.fixture
def provider() -> FirebaseCustomerIdentityProvider:
    return FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False)


# --- 1. a valid token ---------------------------------------------------------------------------------


def test_a_valid_phone_token_yields_the_verified_uid_and_phone(provider: FirebaseCustomerIdentityProvider,
                                                               certs: list[str]) -> None:
    identity = provider.verify(_token())
    assert identity == VerifiedCustomerIdentity(provider="firebase", subject=UID, phone_number=PHONE)
    assert certs == ["https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"]
    assert PHONE not in repr(identity)  # never printed in full


def test_the_identity_is_the_uid_not_the_phone(provider: FirebaseCustomerIdentityProvider, certs: list[str]) -> None:
    other = provider.verify(_token(sub="firebase-uid-0002", user_id="firebase-uid-0002"))
    assert (other.subject, other.phone_number) == ("firebase-uid-0002", PHONE)


# --- 3-10. every token problem is "invalid" (401 at the route) ----------------------------------------------


@pytest.mark.parametrize("token", [
    "", "not-a-jwt", "a.b.c", "dev-customer-account:cust-1001", "dev:w-1001:vendor_worker",
])
def test_malformed_tokens_are_invalid(provider: FirebaseCustomerIdentityProvider, certs: list[str],
                                      token: str) -> None:
    with pytest.raises(CustomerCredentialsInvalid):
        provider.verify(token)


@pytest.mark.parametrize(("label", "make"), [
    ("invalid signature (another key)", lambda: _token(key=OTHER_SIGNING_KEY)),
    ("unknown key id", lambda: _token(kid="not-a-google-key")),
    ("expired", lambda: _token(iat=int(time.time()) - 7200, exp=int(time.time()) - 3600)),
    ("issued in the future", lambda: _token(iat=int(time.time()) + 3600, exp=int(time.time()) + 7200)),
    ("wrong audience / project", lambda: _token(aud="another-project")),
    ("wrong issuer", lambda: _token(iss="https://securetoken.google.com/another-project")),
    ("issuer of another service", lambda: _token(iss="https://accounts.google.com")),
    ("no subject", lambda: _token(drop=("sub",))),
    ("empty subject", lambda: _token(sub="")),
    ("email sign-in, not phone", lambda: _token(firebase={"sign_in_provider": "password"})),
    ("anonymous sign-in", lambda: _token(firebase={"sign_in_provider": "anonymous"})),
    # R1 identity: a custom-token sign-in is refused while `custom` is not an
    # accepted kind (this provider: the default, `phone` only) — even with
    # valid `eh_*` claims. Acceptance and its own refusals: section 12 below.
    ("custom-token sign-in, custom not accepted", lambda: _custom_token()),
    ("custom-token sign-in, phone claims only", lambda: _token(firebase={"sign_in_provider": "custom"})),
    ("no firebase claim", lambda: _token(drop=("firebase",))),
    ("no phone claim", lambda: _token(drop=("phone_number",))),
    ("phone not E.164 (local)", lambda: _token(phone_number="09876501234")),
    ("phone not E.164 (spaces)", lambda: _token(phone_number="+91 98765 01234")),
    ("phone not E.164 (no plus)", lambda: _token(phone_number="919876501234")),
    ("phone not text", lambda: _token(phone_number=919876501234)),
])
def test_unacceptable_tokens_are_invalid(provider: FirebaseCustomerIdentityProvider, certs: list[str],
                                         label: str, make: Any) -> None:
    with pytest.raises(CustomerCredentialsInvalid):
        provider.verify(make())


def test_an_unsigned_token_is_invalid(provider: FirebaseCustomerIdentityProvider, certs: list[str]) -> None:
    header, payload, _ = _token().split(".")
    with pytest.raises(CustomerCredentialsInvalid):
        provider.verify(f"{header}.{payload}.")


# --- 11. key-fetch failure is 503, not 401 -----------------------------------------------------------------


def test_a_certificate_fetch_failure_is_unavailable(provider: FirebaseCustomerIdentityProvider,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    def unreachable(_request: Any, _url: str) -> dict[str, str]:
        raise google.auth.exceptions.TransportError("Could not fetch certificates")

    monkeypatch.setattr(google.oauth2.id_token, "_fetch_certs", unreachable)
    with pytest.raises(CustomerAuthUnavailable):
        provider.verify(_token())


# --- configuration: project id, no credentials, emulator refusal -----------------------------------------------


def test_no_credentials_are_needed(monkeypatch: pytest.MonkeyPatch, certs: list[str]) -> None:
    """Only the project id: no service account, no Application Default
    Credentials (pointing ADC at a missing file would break if read)."""
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "Z:/does/not/exist.json")
    provider = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False)
    assert provider.verify(_token()).subject == UID


@pytest.mark.parametrize("project_id", ["", "   "])
def test_a_project_id_is_required(project_id: str) -> None:
    with pytest.raises(ValueError):
        FirebaseCustomerIdentityProvider(project_id, allow_emulator=False)


def test_the_emulator_is_refused_where_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, "127.0.0.1:9099")
    with pytest.raises(RuntimeError):
        FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False)


def test_an_emulator_appearing_later_makes_verification_fail_closed(provider: FirebaseCustomerIdentityProvider,
                                                                    certs: list[str],
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, "127.0.0.1:9099")
    unsigned = _token().rsplit(".", 1)[0] + "."
    with pytest.raises(CustomerAuthUnavailable):
        provider.verify(unsigned)
    with pytest.raises(CustomerAuthUnavailable):
        provider.verify(_token())


def test_the_emulator_is_usable_where_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Development/test only: the SDK's emulator mode (unsigned tokens)."""
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, "127.0.0.1:9099")
    provider = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=True)
    unsigned = _token().rsplit(".", 1)[0] + "."
    assert provider.verify(unsigned).subject == UID


# --- 12. R1 identity: the `custom` sign-in kind (R1_IDENTITY_DESIGN.md §7, NEW / RECONSTRUCTED) ------------------


@pytest.fixture
def custom_provider() -> FirebaseCustomerIdentityProvider:
    return FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, accepted_kinds=("phone", "custom"))


def test_a_valid_custom_token_yields_the_uid_and_the_eh_phone(custom_provider: FirebaseCustomerIdentityProvider,
                                                              certs: list[str]) -> None:
    identity = custom_provider.verify(_custom_token())
    assert identity == VerifiedCustomerIdentity(provider="firebase", subject=UID, phone_number=PHONE, method="custom")
    assert PHONE not in repr(identity)  # never printed in full


def test_both_kinds_side_by_side(custom_provider: FirebaseCustomerIdentityProvider, certs: list[str]) -> None:
    """R-7 dual acceptance window: a phone sign-in still works unchanged."""
    assert custom_provider.verify(_token()) == VerifiedCustomerIdentity(
        provider="firebase", subject=UID, phone_number=PHONE, method="phone")


def test_custom_only_refuses_phone_sign_in(certs: list[str]) -> None:
    """After the apps migrate (`FIREBASE_ACCEPTED_SIGNIN_KINDS=custom`)."""
    provider = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, accepted_kinds=("custom",))
    assert provider.verify(_custom_token()).method == "custom"
    with pytest.raises(CustomerCredentialsInvalid):
        provider.verify(_token())


def test_a_custom_token_phone_number_claim_is_ignored(custom_provider: FirebaseCustomerIdentityProvider,
                                                      certs: list[str]) -> None:
    """R-3: on a custom-token session only `eh_phone` is trusted."""
    identity = custom_provider.verify(_custom_token(phone_number="+919000000999"))
    assert identity.phone_number == PHONE


@pytest.mark.parametrize(("label", "make"), [
    # eh_v: exactly the integer 1
    ("no eh_v", lambda: _custom_token(drop=("eh_v",))),
    ("eh_v 2", lambda: _custom_token(eh_v=2)),
    ("eh_v 0", lambda: _custom_token(eh_v=0)),
    ("eh_v as text", lambda: _custom_token(eh_v="1")),
    ("eh_v as boolean", lambda: _custom_token(eh_v=True)),
    ("eh_v as float", lambda: _custom_token(eh_v=1.5)),
    # eh_role: the role this provider serves (customer)
    ("no eh_role", lambda: _custom_token(drop=("eh_role",))),
    ("eh_role partner (role mismatch)", lambda: _custom_token(eh_role="partner")),
    ("eh_role in other case", lambda: _custom_token(eh_role="Customer")),
    ("eh_role staff", lambda: _custom_token(eh_role="staff")),
    ("eh_role as list", lambda: _custom_token(eh_role=["customer"])),
    # eh_phone: E.164 text
    ("no eh_phone", lambda: _custom_token(drop=("eh_phone",))),
    ("phone_number present without eh_phone", lambda: _custom_token(drop=("eh_phone",), phone_number=PHONE)),
    ("eh_phone local", lambda: _custom_token(eh_phone="09876501234")),
    ("eh_phone with spaces", lambda: _custom_token(eh_phone="+91 98765 01234")),
    ("eh_phone without plus", lambda: _custom_token(eh_phone="919876501234")),
    ("eh_phone as number", lambda: _custom_token(eh_phone=919876501234)),
    ("eh_phone empty", lambda: _custom_token(eh_phone="")),
    # eh_pv_at: epoch seconds, at most 60 s in the future (R1-FU1 clock skew)
    ("no eh_pv_at", lambda: _custom_token(drop=("eh_pv_at",))),
    ("eh_pv_at 10 minutes in the future", lambda: _custom_token(eh_pv_at=int(time.time()) + 600)),
    ("eh_pv_at as text", lambda: _custom_token(eh_pv_at=str(int(time.time()) - 30))),
    ("eh_pv_at as boolean", lambda: _custom_token(eh_pv_at=True)),
    ("eh_pv_at zero", lambda: _custom_token(eh_pv_at=0)),
    ("eh_pv_at negative", lambda: _custom_token(eh_pv_at=-5)),
    # the SDK checks still apply to custom sessions
    ("custom, invalid signature", lambda: _custom_token(key=OTHER_SIGNING_KEY)),
    ("custom, expired", lambda: _custom_token(iat=int(time.time()) - 7200, exp=int(time.time()) - 3600)),
    ("custom, wrong audience", lambda: _custom_token(aud="another-project")),
    ("custom, wrong issuer", lambda: _custom_token(iss="https://securetoken.google.com/another-project")),
    ("custom, no subject", lambda: _custom_token(drop=("sub",))),
    ("custom, other provider name", lambda: _custom_token(firebase={"sign_in_provider": "Custom"})),
])
def test_unacceptable_custom_tokens_are_invalid(custom_provider: FirebaseCustomerIdentityProvider,
                                                certs: list[str], label: str, make: Any) -> None:
    with pytest.raises(CustomerCredentialsInvalid):
        custom_provider.verify(make())


# R1-FU1: eh_pv_at may be up to CLAIM_CLOCK_SKEW_SECONDS (60) ahead of the API's clock.


def test_the_clock_skew_allowance_is_60_seconds() -> None:
    assert CLAIM_CLOCK_SKEW_SECONDS == 60


def test_eh_pv_at_30_seconds_in_the_future_is_accepted(custom_provider: FirebaseCustomerIdentityProvider,
                                                       certs: list[str]) -> None:
    identity = custom_provider.verify(_custom_token(eh_pv_at=int(time.time()) + 30))
    assert (identity.subject, identity.method) == (UID, "custom")


def test_eh_pv_at_120_seconds_in_the_future_is_refused(custom_provider: FirebaseCustomerIdentityProvider,
                                                       certs: list[str]) -> None:
    with pytest.raises(CustomerCredentialsInvalid):
        custom_provider.verify(_custom_token(eh_pv_at=int(time.time()) + 120))


@pytest.mark.parametrize(("offset", "accepted"), [
    (-1, True), (0, True), (30, True), (60, True), (60.5, False), (61, False), (120, False),
])
def test_the_skew_boundary_is_exact(offset: float, accepted: bool) -> None:
    """With a fixed clock: up to and including now + 60 s is accepted; anything later is refused."""
    now = 1_800_000_000.0
    claims = {"sub": UID, "firebase": {"sign_in_provider": "custom"},
              "eh_v": 1, "eh_role": "customer", "eh_phone": PHONE, "eh_pv_at": now + offset}
    if accepted:
        assert _identity_from(claims, accepted_kinds=frozenset({"custom"}), now=now).subject == UID
    else:
        with pytest.raises(CustomerCredentialsInvalid):
            _identity_from(claims, accepted_kinds=frozenset({"custom"}), now=now)


@pytest.mark.parametrize("value", [0, -5, 0.0, float("nan"), float("inf"), float("-inf"), True, False, "1"])
def test_the_skew_allowance_does_not_relax_the_other_eh_pv_at_checks(value: Any) -> None:
    claims = {"sub": UID, "firebase": {"sign_in_provider": "custom"},
              "eh_v": 1, "eh_role": "customer", "eh_phone": PHONE, "eh_pv_at": value}
    with pytest.raises(CustomerCredentialsInvalid):
        _identity_from(claims, accepted_kinds=frozenset({"custom"}), now=1_800_000_000.0)


def test_a_partner_provider_accepts_only_partner_custom_tokens(certs: list[str]) -> None:
    """R-2: the role check is in the verifier."""
    partner = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, expected_role="partner",
                                               accepted_kinds=("custom",))
    assert partner.verify(_custom_token(eh_role="partner")).subject == UID
    with pytest.raises(CustomerCredentialsInvalid):
        partner.verify(_custom_token(eh_role="customer"))


@pytest.mark.parametrize(("kwargs", "error"), [
    ({"accepted_kinds": ()}, ValueError), ({"accepted_kinds": ("password",)}, ValueError),
    ({"accepted_kinds": ("phone", "anonymous")}, ValueError), ({"expected_role": "staff"}, ValueError),
])
def test_the_configuration_is_validated(kwargs: dict[str, Any], error: type[Exception]) -> None:
    with pytest.raises(error):
        FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, **kwargs)


def test_a_custom_token_against_the_emulator_is_refused_in_production(
        custom_provider: FirebaseCustomerIdentityProvider, certs: list[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, "127.0.0.1:9099")
    with pytest.raises(CustomerAuthUnavailable):
        custom_provider.verify(_custom_token().rsplit(".", 1)[0] + ".")


# --- 13. R1 identity (O-5): revocation-checked verification for sensitive routes ----------------------------------
# The SDK's own `verify_id_token(..., check_revoked=True)` runs; only the
# user-record lookup it makes (`Client.get_user`, a Firebase call) is replaced.


class _UserRecord:
    def __init__(self, *, disabled: bool = False, tokens_valid_after_timestamp: int = 0) -> None:
        self.disabled = disabled
        self.tokens_valid_after_timestamp = tokens_valid_after_timestamp


@pytest.fixture
def user_lookup(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """`[outcome]`: what the lookup returns (a record) or raises; calls are
    recorded after it."""
    from firebase_admin import _auth_client

    state: list[Any] = [_UserRecord()]

    def get_user(_client: Any, uid: str) -> Any:
        state.append(uid)
        if isinstance(state[0], Exception):
            raise state[0]
        return state[0]

    monkeypatch.setattr(_auth_client.Client, "get_user", get_user)
    return state


@pytest.fixture
def checking_provider() -> FirebaseCustomerIdentityProvider:
    # A local, anonymous credential stands in for Application Default Credentials.
    return FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, accepted_kinds=("phone", "custom"),
                                            revocation_credential=_VerificationOnlyCredential())


@pytest.mark.parametrize("make", [_token, _custom_token])
def test_a_live_session_passes_the_revocation_check(checking_provider: FirebaseCustomerIdentityProvider,
                                                    certs: list[str], user_lookup: list[Any], make: Any) -> None:
    assert checking_provider.checks_revocation
    assert checking_provider.verify(make(), check_revoked=True).subject == UID
    assert user_lookup[1:] == [UID]


def test_the_default_path_makes_no_revocation_call(checking_provider: FirebaseCustomerIdentityProvider,
                                                   certs: list[str], user_lookup: list[Any]) -> None:
    assert checking_provider.verify(_custom_token()).subject == UID
    assert user_lookup[1:] == []


@pytest.mark.parametrize(("label", "outcome"), [
    # Built when the test RUNS (a collection-time timestamp goes stale in a long full-suite run).
    ("revoked after the token was issued",
     lambda: _UserRecord(tokens_valid_after_timestamp=(int(time.time()) + 5) * 1000)),
    ("user disabled", lambda: _UserRecord(disabled=True)),
    ("user deleted", lambda: __import__("firebase_admin.auth", fromlist=["UserNotFoundError"])
     .UserNotFoundError("No user record found.")),
])
def test_a_revoked_session_is_invalid(checking_provider: FirebaseCustomerIdentityProvider, certs: list[str],
                                      user_lookup: list[Any], label: str, outcome: Any) -> None:
    user_lookup[0] = outcome()
    with pytest.raises(CustomerCredentialsInvalid):
        checking_provider.verify(_custom_token(), check_revoked=True)
    # The same token still passes the per-request (unchecked) path: the check is per route.
    assert checking_provider.verify(_custom_token()).subject == UID


@pytest.mark.parametrize("make_error", [
    lambda: google.auth.exceptions.DefaultCredentialsError("no credentials"),
    lambda: google.auth.exceptions.RefreshError("refresh failed"),
    lambda: google.auth.exceptions.TransportError("unreachable"),
    lambda: __import__("firebase_admin.exceptions", fromlist=["UnavailableError"]).UnavailableError("down"),
])
def test_a_revocation_check_that_cannot_run_fails_closed(checking_provider: FirebaseCustomerIdentityProvider,
                                                         certs: list[str], user_lookup: list[Any],
                                                         make_error: Any) -> None:
    user_lookup[0] = make_error()
    with pytest.raises(CustomerAuthUnavailable):
        checking_provider.verify(_custom_token(), check_revoked=True)


def test_without_a_revocation_credential_a_requested_check_fails_closed(
        custom_provider: FirebaseCustomerIdentityProvider, certs: list[str], user_lookup: list[Any]) -> None:
    """Never a silent fallback to the unchecked path."""
    assert not custom_provider.checks_revocation
    with pytest.raises(CustomerAuthUnavailable):
        custom_provider.verify(_custom_token(), check_revoked=True)
    assert user_lookup[1:] == []


def test_skipping_revocation_checks_exists_only_outside_production(certs: list[str],
                                                                  user_lookup: list[Any]) -> None:
    """Development / test with FIREBASE_CHECK_REVOKED off: the token is still
    fully verified, only the lookup is skipped. Production can't be built so."""
    with pytest.raises(ValueError):
        FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=False, skip_revocation_checks=True)
    with pytest.raises(ValueError):
        FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=True, skip_revocation_checks=True,
                                         revocation_credential=_VerificationOnlyCredential())
    development = FirebaseCustomerIdentityProvider(PROJECT, allow_emulator=True, skip_revocation_checks=True)
    assert development.verify(_token(), check_revoked=True).subject == UID
    with pytest.raises(CustomerCredentialsInvalid):
        development.verify(_token(key=OTHER_SIGNING_KEY), check_revoked=True)
    assert user_lookup[1:] == []


def test_an_invalid_token_is_refused_before_any_revocation_call(checking_provider: FirebaseCustomerIdentityProvider,
                                                                certs: list[str], user_lookup: list[Any]) -> None:
    for token in (_custom_token(key=OTHER_SIGNING_KEY), _custom_token(eh_role="partner"), "not-a-jwt"):
        with pytest.raises(CustomerCredentialsInvalid):
            checking_provider.verify(token, check_revoked=True)
    # A bad signature never reaches the lookup; the role check runs after the SDK (one lookup, then refused).
    assert user_lookup[1:] == [UID]
