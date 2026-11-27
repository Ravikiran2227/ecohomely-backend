"""M9a: production configuration hardening.

- API documentation and the public schema are never served in production.
- Optional HSTS header.
- `python -m app.core.config_check`: validates a configuration without
  starting the API, prints no secret values, refuses `FORWARDED_ALLOW_IPS=*`
  in production.
- The Docker image no longer trusts forwarded headers from any address."""

from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.auth.dev_provider import DevTokenAuthProvider
from app.core import config_check
from app.main import create_app
from tests.conftest import PRODUCTION_SETTINGS, StubDatabase, make_settings, production_settings
from tests.production_auth import create_production_app

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DOC_PATHS = ("/docs", "/redoc", "/openapi.json")


# --- API documentation -----------------------------------------------------------------------------


def test_development_and_test_still_serve_the_docs() -> None:
    for env in ("development", "test"):
        app = create_app(make_settings(app_env=env), database=StubDatabase(), auth_provider=DevTokenAuthProvider())
        with TestClient(app) as client:
            for path in DOC_PATHS:
                assert client.get(path).status_code == 200, (env, path)


def test_production_serves_no_docs_or_schema() -> None:
    app = create_production_app(StubDatabase())  # type: ignore[arg-type]
    with TestClient(app, raise_server_exceptions=False) as client:
        for path in DOC_PATHS:
            assert client.get(path).status_code == 404, path
        assert client.get("/docs/oauth2-redirect").status_code == 404
        assert client.get("/health").status_code == 200  # the app itself is up
    assert app.openapi()["paths"]  # in-process schema (route tests) still works


def test_docs_can_be_switched_off_outside_production() -> None:
    app = create_app(make_settings(api_docs_enabled=False), database=StubDatabase(),
                     auth_provider=DevTokenAuthProvider())
    with TestClient(app) as client:
        for path in DOC_PATHS:
            assert client.get(path).status_code == 404


def test_production_refuses_docs_explicitly_enabled() -> None:
    with pytest.raises(ValidationError, match="API_DOCS_ENABLED must not be true"):
        production_settings(api_docs_enabled=True)
    assert production_settings(api_docs_enabled=False).api_docs_served is False
    assert production_settings().api_docs_served is False


# --- HSTS ---------------------------------------------------------------------------------------------


def test_no_hsts_by_default() -> None:
    app = create_production_app(StubDatabase())  # type: ignore[arg-type]
    with TestClient(app) as client:
        assert "strict-transport-security" not in client.get("/health").headers


def test_hsts_on_every_response_when_configured() -> None:
    app = create_production_app(StubDatabase(), settings={"hsts_max_age_seconds": 300})  # type: ignore[arg-type]
    with TestClient(app, raise_server_exceptions=False) as client:
        for path in ("/health", "/api/v1/customer/jobs", "/no-such-route"):  # 200, 401, 404
            assert client.get(path).headers["strict-transport-security"] == "max-age=300", path


@pytest.mark.parametrize("value", [-1, 63072001])
def test_hsts_bounds(value: int) -> None:
    with pytest.raises(ValidationError):
        make_settings(hsts_max_age_seconds=value)


# --- config_check -------------------------------------------------------------------------------------

SECRET = "s3cr3t-Pa55word"
PROD_DB = f"postgresql+psycopg://ecohomely:{SECRET}@db.internal.example:5432/ecohomely?sslmode=require"


def _env(monkeypatch: pytest.MonkeyPatch, values: dict[str, object]) -> None:
    for key in list(PRODUCTION_SETTINGS) + ["DATABASE_URL", "APP_ENV", "API_DOCS_ENABLED",
                                            "HSTS_MAX_AGE_SECONDS", "SERVICE_AREA_ENFORCEMENT_ENABLED",
                                            "DEPLOYMENT_ENV"]:
        monkeypatch.delenv(key.upper(), raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key.upper(), str(value).lower() if isinstance(value, bool) else str(value))


@pytest.fixture
def production_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # M9b: a valid production deployment names itself and uses its project
    # (F-1: ecohomely-app, for customer and worker sign-in).
    _env(monkeypatch, {**PRODUCTION_SETTINGS, "database_url": PROD_DB, "deployment_env": "production",
                       "firebase_project_id": "ecohomely-app", "worker_firebase_project_id": "ecohomely-app"})


def test_a_valid_production_configuration_passes(production_env: None) -> None:
    report = config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, env_file=None)
    assert report.ok, report.render()
    text = report.render()
    assert "RESULT: OK" in text
    assert "API docs (/docs, /redoc, /openapi.json): off" in text
    assert "database: postgresql, remote, sslmode=require" in text
    assert "HSTS is off" in text  # a warning, not an error


def test_never_prints_secrets(production_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for environ in ({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, {"FORWARDED_ALLOW_IPS": "*"}):
        text = config_check.check(environ, env_file=None).render()
        for leaked in (SECRET, "db.internal.example", "ecohomely:"):
            assert leaked not in text
    # An invalid configuration: the error text never echoes the input either.
    monkeypatch.setenv("DATABASE_URL", PROD_DB.replace("?sslmode=require", ""))
    text = config_check.check({}, env_file=None).render()
    assert "RESULT: REFUSED" in text and "sslmode" in text
    assert SECRET not in text and "db.internal.example" not in text


def test_production_refuses_forwarded_allow_all(production_env: None) -> None:
    report = config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.1, *"}, env_file=None)
    assert not report.ok
    assert any("FORWARDED_ALLOW_IPS must not be '*'" in e for e in report.errors)


def test_production_refuses_without_forwarded_allow_ips(production_env: None) -> None:
    report = config_check.check({}, env_file=None)
    assert not report.ok  # F2 (handover 10F): the public rate limit needs the ingress range
    assert any("FORWARDED_ALLOW_IPS must be set" in e for e in report.errors)  # F2: an error, not a warning


def test_settings_errors_are_reported(production_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_DEV_AUTH", "true")
    monkeypatch.setenv("API_DOCS_ENABLED", "true")
    report = config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, env_file=None)
    assert not report.ok
    assert report.errors


def test_service_area_file_is_validated_when_enforced(production_env: None, monkeypatch: pytest.MonkeyPatch,
                                                      tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    monkeypatch.setenv("SERVICE_AREA_ENFORCEMENT_ENABLED", "true")
    monkeypatch.setenv("SERVICE_AREA_CONFIG_PATH", str(missing))
    report = config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, env_file=None)
    assert not report.ok
    assert any("SERVICE_AREA_ENFORCEMENT_ENABLED" in e for e in report.errors)


def test_development_needs_no_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, {"app_env": "development", "database_url": "postgresql+psycopg://u:p@127.0.0.1:5432/x"})
    report = config_check.check({"FORWARDED_ALLOW_IPS": "*"}, env_file=None)
    assert report.ok, report.render()
    assert report.warnings == []
    assert "API docs (/docs, /redoc, /openapi.json): served" in report.render()


def test_cli_exit_codes(production_env: None, monkeypatch: pytest.MonkeyPatch,
                        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "10.0.0.0/16")
    assert config_check.main(["--no-env-file"]) == 0
    assert "RESULT: OK" in capsys.readouterr().out
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    assert config_check.main(["--no-env-file"]) == 1
    assert "RESULT: REFUSED" in capsys.readouterr().out


# --- Docker image -------------------------------------------------------------------------------------


def test_dockerfile_does_not_trust_every_proxy() -> None:
    dockerfile = (BACKEND_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert '"*"' not in dockerfile
    assert "--forwarded-allow-ips" not in dockerfile
    assert "ENV FORWARDED_ALLOW_IPS=127.0.0.1,::1" in dockerfile
    assert '"--proxy-headers"' in dockerfile
