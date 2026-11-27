"""Module 55E-1: the customer identity seam, the fail-closed startup rules
and route mounting.

    production  → customer_auth_provider=firebase + FIREBASE_PROJECT_ID, no dev
                  auth, no emulator; anything else refuses to start
    dev / test  → the Module 54 `dev-customer-account:` principal, unchanged

Route behaviour uses `FakeCustomerIdentityProvider` (no Firebase); the real
Firebase adapter has its own suite (`test_customer_auth_firebase.py`)."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.v1.router import API_V1_PREFIX
from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_customer_provider import DevCustomerIdentityProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.auth.firebase_customer_provider import EMULATOR_HOST_ENV_VAR, FirebaseCustomerIdentityProvider
from app.core.config import Settings
from app.customers.identity import (
    CurrentCustomerIdentity, CustomerAuthUnavailable, CustomerCredentialsForbidden, VerifiedCustomerIdentity,
)
from app.db.session import Database
from app.main import create_app
from tests.conftest import (
    PRODUCTION_SETTINGS, FakeCustomerIdentityProvider, StubDatabase, bearer, make_settings, production_settings,
)

PROJECT = "ecohomely-prod-test"
CUSTOMER_PATHS = {
    f"{API_V1_PREFIX}/customer/catalog",
    f"{API_V1_PREFIX}/customer/jobs",
    f"{API_V1_PREFIX}/customer/jobs/{{job_id}}",
    f"{API_V1_PREFIX}/customer/jobs/{{job_id}}/timeline",
    f"{API_V1_PREFIX}/customer/jobs/{{job_id}}/completion",
    f"{API_V1_PREFIX}/customer/jobs/{{job_id}}/confirmation",
}
VALID = VerifiedCustomerIdentity(provider="firebase", subject="firebase-uid-1", phone_number="+919876501234")


@pytest.fixture(autouse=True)
def _no_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV_VAR, raising=False)


def _production(**overrides: Any) -> Settings:
    # Phase 2.9A: on top of the complete production configuration, so each
    # refusal below is caused by its own override only.
    return production_settings(**{"firebase_project_id": PROJECT, **overrides})


def _paths(app: Any) -> set[str]:
    return set(app.openapi()["paths"])


def _dev_paths(app: Any) -> set[str]:
    return {p for p in _paths(app) if p.startswith(f"{API_V1_PREFIX}/dev/")}


# --- 12-15. production startup fails closed ------------------------------------------------------------------


@pytest.mark.parametrize(("label", "overrides"), [
    ("dev customer provider", {"customer_auth_provider": "dev"}),
    ("dev auth enabled", {"enable_dev_auth": True}),
    ("no project id", {"firebase_project_id": None}),
    ("blank project id", {"firebase_project_id": "   "}),
    ("emulator host configured", {"firebase_auth_emulator_host": "127.0.0.1:9099"}),
    # R1 identity: revocation checks on sensitive routes are mandatory in production (O-5).
    ("revocation check off", {"firebase_check_revoked": False}),
    ("unknown sign-in kind", {"firebase_accepted_signin_kinds": "phone,password"}),
    ("empty sign-in kinds", {"firebase_accepted_signin_kinds": " , "}),
    # R1-FU1: the Worker API's sign-in kinds, same validation.
    ("unknown worker sign-in kind", {"worker_firebase_accepted_signin_kinds": "phone,password"}),
    ("empty worker sign-in kinds", {"worker_firebase_accepted_signin_kinds": " , "}),
])
def test_a_misconfigured_production_refuses_to_start(label: str, overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _production(**overrides)


# --- R1 identity: accepted sign-in kinds, revocation, F-1 ------------------------------------------------------------


def test_production_refuses_to_start_without_explicit_sign_in_kinds() -> None:
    """The default (`phone`) is never assumed in production: the setting must be stated."""
    values = {k: v for k, v in PRODUCTION_SETTINGS.items() if k != "firebase_accepted_signin_kinds"}
    with pytest.raises(ValidationError, match="FIREBASE_ACCEPTED_SIGNIN_KINDS must be set explicitly"):
        make_settings(**{**values, "firebase_project_id": PROJECT})
    for kinds, expected in (("phone", ("phone",)), ("custom", ("custom",)), (" Phone , custom ", ("phone", "custom")),
                            ("phone,custom,phone", ("phone", "custom"))):
        assert _production(firebase_accepted_signin_kinds=kinds).accepted_signin_kinds == expected


def test_production_with_firebase_worker_auth_refuses_to_start_without_explicit_worker_sign_in_kinds() -> None:
    """R1-FU1: the Worker API's kinds are their own setting, never inherited or defaulted in production."""
    values = {k: v for k, v in PRODUCTION_SETTINGS.items() if k != "worker_firebase_accepted_signin_kinds"}
    with pytest.raises(ValidationError, match="WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS must be set explicitly"):
        make_settings(**values)
    # Stating only the customer setting (even as phone,custom) does not satisfy it.
    with pytest.raises(ValidationError, match="WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS must be set explicitly"):
        make_settings(**{**values, "firebase_accepted_signin_kinds": "phone,custom"})
    for kinds, expected in (("phone", ("phone",)), ("custom", ("custom",)), (" Phone , custom ", ("phone", "custom")),
                            ("custom,phone,custom", ("custom", "phone"))):
        assert _production(worker_firebase_accepted_signin_kinds=kinds).worker_accepted_signin_kinds == expected


@pytest.mark.parametrize("env", ["development", "test"])
def test_outside_production_firebase_worker_auth_defaults_to_phone(env: str) -> None:
    settings = make_settings(app_env=env, worker_auth_provider="firebase",
                             worker_firebase_project_id="ecohomely-dev-4e198")
    assert settings.worker_accepted_signin_kinds == ("phone",)


def test_the_unknown_worker_sign_in_kind_error_names_the_worker_setting() -> None:
    with pytest.raises(ValidationError, match="WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS must list sign-in kinds"):
        make_settings(worker_firebase_accepted_signin_kinds="password")
    with pytest.raises(ValidationError, match=r"(?<!WORKER_)FIREBASE_ACCEPTED_SIGNIN_KINDS must list sign-in kinds"):
        make_settings(firebase_accepted_signin_kinds="password")


def test_development_defaults_to_phone_only_without_revocation_checks() -> None:
    settings = make_settings()
    assert (settings.accepted_signin_kinds, settings.firebase_check_revoked) == (("phone",), False)
    assert settings.worker_accepted_signin_kinds == ("phone",)


@pytest.mark.parametrize("env", ["development", "test"])
@pytest.mark.parametrize("field", ["firebase_project_id", "worker_firebase_project_id"])
def test_the_production_firebase_project_is_refused_outside_production(env: str, field: str) -> None:
    """F-1 / R-5: a development or test API never verifies production sign-ins."""
    with pytest.raises(ValidationError, match="must not be the production Firebase project ecohomely-app"):
        make_settings(app_env=env, customer_auth_provider="firebase", worker_auth_provider="firebase",
                      **{"firebase_project_id": "ecohomely-dev-4e198",
                         "worker_firebase_project_id": "ecohomely-dev-4e198", field: "ecohomely-app"})


def test_production_providers_get_the_kinds_role_and_a_revocation_credential() -> None:
    """Startup builds both real providers from the settings; the revocation
    credential (Application Default Credentials) is not loaded at startup."""
    from firebase_admin import credentials as firebase_credentials

    # R1-FU1: each API gets its own setting (different values here, to prove they are not shared).
    app = create_app(_production(firebase_accepted_signin_kinds="phone,custom",
                                 worker_firebase_accepted_signin_kinds="custom"), database=StubDatabase())
    customer = app.state.customer_identity_provider
    assert isinstance(customer, FirebaseCustomerIdentityProvider)
    assert (customer.expected_role, customer.accepted_kinds, customer.checks_revocation) == (
        "customer", frozenset({"phone", "custom"}), True)
    assert isinstance(customer._revocation_app.credential, firebase_credentials.ApplicationDefault)
    worker_verifier = app.state.worker_identity_provider._verifier
    assert (worker_verifier.expected_role, worker_verifier.accepted_kinds, worker_verifier.checks_revocation) == (
        "partner", frozenset({"custom"}), True)
    # And the other way round: custom on the Worker API does not open it on the Customer API.
    swapped = create_app(_production(firebase_accepted_signin_kinds="phone",
                                     worker_firebase_accepted_signin_kinds="phone,custom"), database=StubDatabase())
    assert swapped.state.customer_identity_provider.accepted_kinds == frozenset({"phone"})
    assert swapped.state.worker_identity_provider._verifier.accepted_kinds == frozenset({"phone", "custom"})


def test_without_the_revocation_setting_the_providers_have_no_revocation_credential() -> None:
    app = create_app(make_settings(app_env="development", customer_auth_provider="firebase",
                                   firebase_project_id="ecohomely-dev-4e198"), database=StubDatabase())
    provider = app.state.customer_identity_provider
    assert (provider.checks_revocation, provider._skip_revocation_checks) == (False, True)
    production = create_app(_production(), database=StubDatabase()).state.customer_identity_provider
    assert (production.checks_revocation, production._skip_revocation_checks) == (True, False)


def test_the_customer_auth_provider_defaults_to_dev_so_an_unconfigured_production_refuses() -> None:
    with pytest.raises(ValidationError):
        make_settings(app_env="production")


def test_an_emulator_host_in_the_environment_refuses_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV_VAR, "127.0.0.1:9099")
    with pytest.raises(ValidationError):
        _production()


def test_the_production_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # Phase 2.9A: the rest of the complete production configuration, from the environment too.
    complete = {name.upper(): str(value).lower() if isinstance(value, bool) else str(value)
                for name, value in PRODUCTION_SETTINGS.items()}
    for name, value in {**complete, "DATABASE_URL": "postgresql+psycopg://u:p@db:5432/eco?sslmode=require",
                        "CUSTOMER_AUTH_PROVIDER": "firebase", "FIREBASE_PROJECT_ID": PROJECT}.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (settings.customer_auth_provider, settings.firebase_project_id, settings.dev_auth_active) == (
        "firebase", PROJECT, False)
    monkeypatch.delenv("FIREBASE_PROJECT_ID")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_a_well_configured_production_starts_with_firebase_and_no_dev_principal() -> None:
    app = create_app(_production(), database=StubDatabase())
    assert isinstance(app.state.customer_identity_provider, FirebaseCustomerIdentityProvider)
    assert app.state.customer_identity_provider.project_id == PROJECT
    assert app.state.actor_provider is None
    assert app.state.auth_provider is None


def test_firebase_mode_needs_a_project_id_in_every_environment() -> None:
    for env in ("development", "test"):
        with pytest.raises(ValidationError):
            make_settings(app_env=env, customer_auth_provider="firebase")


def test_the_emulator_is_allowed_outside_production() -> None:
    settings = make_settings(app_env="development", customer_auth_provider="firebase",
                             firebase_project_id="ecohomely-dev", firebase_auth_emulator_host="127.0.0.1:9099")
    assert settings.customer_auth_provider == "firebase"


def test_a_dev_provider_can_never_serve_production() -> None:
    dev_provider = DevCustomerIdentityProvider(DevActorAuthProvider(), DevTokenAuthProvider())
    with pytest.raises(RuntimeError):
        create_app(_production(), database=StubDatabase(), customer_identity_provider=dev_provider)


# --- 16-17. development / test keep the Module 54 principal ---------------------------------------------------------


@pytest.mark.parametrize("env", ["development", "test"])
def test_dev_and_test_with_dev_auth_use_the_dev_customer_principal(env: str) -> None:
    app = create_app(make_settings(app_env=env, enable_dev_auth=True), database=StubDatabase())
    assert isinstance(app.state.customer_identity_provider, DevCustomerIdentityProvider)
    assert CUSTOMER_PATHS <= _paths(app)
    assert f"{API_V1_PREFIX}/dev/customer/jobs" in _paths(app)


def test_without_dev_auth_or_firebase_no_customer_api_exists() -> None:
    app = create_app(make_settings(app_env="development", enable_dev_auth=False), database=StubDatabase())
    assert app.state.customer_identity_provider is None
    assert not CUSTOMER_PATHS & _paths(app)


# --- 18-19. mounting in Firebase / production mode ------------------------------------------------------------------


def test_production_firebase_mounts_the_customer_api_and_no_dev_route() -> None:
    app = create_app(_production(), database=StubDatabase())
    assert CUSTOMER_PATHS <= _paths(app)
    assert _dev_paths(app) == set()  # no /api/v1/dev/customer/*, no /dev/... at all


def test_firebase_mode_in_development_keeps_dev_routes_dev_only() -> None:
    app = create_app(make_settings(app_env="development", enable_dev_auth=True, customer_auth_provider="firebase",
                                   firebase_project_id="ecohomely-dev"), database=StubDatabase())
    assert isinstance(app.state.customer_identity_provider, FirebaseCustomerIdentityProvider)
    assert CUSTOMER_PATHS <= _paths(app)
    assert f"{API_V1_PREFIX}/dev/customer/jobs" in _paths(app)


# --- Route behaviour through the seam (fake provider) --------------------------------------------------------------


@pytest.fixture
def fake() -> FakeCustomerIdentityProvider:
    return FakeCustomerIdentityProvider({
        "valid-firebase-token": VALID,
        "keys-unavailable": CustomerAuthUnavailable(),
        "not-a-customer": CustomerCredentialsForbidden("Only a customer account may use this endpoint."),
    })


@pytest.fixture
def production_client(fake: FakeCustomerIdentityProvider, seeded_database: Database) -> Iterator[TestClient]:
    app = create_app(_production(), database=seeded_database, customer_identity_provider=fake)
    probe = APIRouter()

    @probe.get("/probe/customer-identity")
    def whoami(identity: CurrentCustomerIdentity) -> dict[str, Any]:
        return {"provider": identity.provider, "subject": identity.subject}

    app.include_router(probe)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_a_valid_identity_is_accepted_by_the_seam(production_client: TestClient,
                                                  fake: FakeCustomerIdentityProvider) -> None:
    response = production_client.get("/probe/customer-identity", headers=bearer("valid-firebase-token"))
    assert response.status_code == 200, response.text
    assert response.json() == {"provider": "firebase", "subject": "firebase-uid-1"}
    assert fake.seen == ["valid-firebase-token"]


def test_a_valid_firebase_identity_has_no_customer_until_module_55e2(production_client: TestClient) -> None:
    """Authentication succeeded; UID → customer mapping does not exist yet,
    so no customer resolves — the existing 'unknown account' answer."""
    response = production_client.get(f"{API_V1_PREFIX}/customer/jobs", headers=bearer("valid-firebase-token"))
    assert response.status_code == 401
    assert response.json()["error"] == {"code": "unauthorized", "message": "No customer account matches this identity.",
                                        "details": None}


MISSING_AUTH_CALLS = [
    ("GET", f"{API_V1_PREFIX}/customer/catalog"),
    ("GET", f"{API_V1_PREFIX}/customer/jobs"),
    ("POST", f"{API_V1_PREFIX}/customer/jobs"),
    ("GET", f"{API_V1_PREFIX}/customer/jobs/job-1001"),
    ("GET", f"{API_V1_PREFIX}/customer/jobs/job-1001/timeline"),
    ("GET", f"{API_V1_PREFIX}/customer/jobs/job-1001/completion"),
    ("POST", f"{API_V1_PREFIX}/customer/jobs/job-1001/confirmation"),
]


@pytest.mark.parametrize(("method", "path"), MISSING_AUTH_CALLS)
def test_missing_authorization_is_401_with_a_bearer_challenge(production_client: TestClient, method: str,
                                                              path: str) -> None:
    response = production_client.request(method, path, json={} if method == "POST" else None)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["message"] == "Authentication required."


@pytest.mark.parametrize("token", ["garbage", "dev-customer-account:cust-1001", "a.b.c"])
def test_an_invalid_token_is_401_and_never_echoed(production_client: TestClient, token: str) -> None:
    response = production_client.get(f"{API_V1_PREFIX}/customer/jobs", headers=bearer(token))
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["message"] == "Invalid or expired credentials."
    assert token not in response.text


def test_verification_unavailable_is_503_not_401(production_client: TestClient) -> None:
    response = production_client.get(f"{API_V1_PREFIX}/customer/jobs", headers=bearer("keys-unavailable"))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "unavailable"


def test_a_forbidden_credential_is_403(production_client: TestClient) -> None:
    response = production_client.get(f"{API_V1_PREFIX}/customer/catalog", headers=bearer("not-a-customer"))
    assert response.status_code == 403


def test_production_exposes_no_dev_customer_route(production_client: TestClient) -> None:
    for path in ("/dev/customer/jobs", "/dev/customer/jobs/job-1001", "/dev/customer/jobs/job-1001/confirmation"):
        response = production_client.get(f"{API_V1_PREFIX}{path}", headers=bearer("dev-customer-account:cust-1001"))
        assert response.status_code in (404, 405), path


def test_the_request_body_cannot_supply_an_identity(production_client: TestClient,
                                                    fake: FakeCustomerIdentityProvider) -> None:
    """Identity comes only from the bearer token: a body naming a customer is
    never consulted (and the create contract rejects unknown fields)."""
    response = production_client.post(f"{API_V1_PREFIX}/customer/jobs", headers={"Idempotency-Key": "key-00000001"},
                                      json={"customer_id": "cust-1001"})
    assert response.status_code == 401
    assert fake.seen == []


# --- 20. a dev customer token in Firebase mode (the REAL Firebase adapter) -------------------------------------------


def test_a_dev_customer_token_is_rejected_by_firebase_mode(seeded_database: Database) -> None:
    """No network: a non-JWT never reaches certificate retrieval."""
    app = create_app(_production(), database=seeded_database)
    with TestClient(app, raise_server_exceptions=False) as client:
        for path in ("/customer/catalog", "/customer/jobs", "/customer/jobs/job-1001"):
            response = client.get(f"{API_V1_PREFIX}{path}", headers=bearer("dev-customer-account:cust-1001"))
            assert response.status_code == 401, path
            assert response.json()["error"]["message"] == "Invalid or expired credentials."


# --- dev compatibility through the seam ------------------------------------------------------------------------------


@pytest.mark.parametrize(("token", "status", "message"), [
    ("dev-customer-account:cust-1001", 200, None),
    ("dev-customer-account:cust-1002", 403, "This customer account is inactive."),
    ("dev-customer-account:cust-9999", 401, "No customer account matches this identity."),
    ("dev:w-1001:vendor_worker", 403, "Workers cannot record customer or quality decisions."),
    ("dev-operations:ops-1", 403, "Only a customer account may use this endpoint."),
    ("dev-customer:job-1001", 403, "Only a customer account may use this endpoint."),
    ("garbage", 401, "Invalid or expired credentials."),
])
def test_dev_mode_gives_the_module_54_answers(api: TestClient, token: str, status: int, message: str | None) -> None:
    response = api.get(f"{API_V1_PREFIX}/customer/catalog", headers=bearer(token))
    assert response.status_code == status, response.text
    if message is not None:
        assert response.json()["error"]["message"] == message
