import pytest
from pydantic import ValidationError

from app.core.config import Settings
from tests.conftest import PRODUCTION_SETTINGS, make_settings, production_settings


def test_valid_settings_load_with_defaults() -> None:
    settings = make_settings()
    assert settings.app_env == "test"
    assert settings.api_port == 8000
    assert settings.log_level == "INFO"
    assert settings.enable_dev_auth is False


def test_reads_values_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@db:5432/eco")
    monkeypatch.setenv("API_PORT", "9000")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.database_url.endswith("/eco")
    assert settings.api_port == 9000
    assert settings.log_level == "DEBUG"


def test_database_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "overrides",
    [
        {"database_url": "sqlite:///local.db"},
        {"database_url": "mysql://u:p@h/db"},
        {"app_env": "staging"},
        {"api_port": 0},
        {"log_level": "VERBOSE"},
    ],
)
def test_invalid_settings_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_dev_auth_cannot_be_enabled_in_production() -> None:
    with pytest.raises(ValidationError):
        make_settings(app_env="production", enable_dev_auth=True)


def test_dev_auth_active_only_when_enabled_outside_production() -> None:
    assert make_settings(enable_dev_auth=True).dev_auth_active is True
    assert make_settings(enable_dev_auth=False).dev_auth_active is False
    assert production_settings().dev_auth_active is False


# --- Phase 2.7: database TLS in production ------------------------------------------------------------------

PRODUCTION = PRODUCTION_SETTINGS
REMOTE = "postgresql+psycopg://app:S3cret%40pw@db.example.postgres.database.azure.com:5432/ecohomely"


@pytest.mark.parametrize("query", ["?sslmode=require", "?sslmode=verify-full", "?sslmode=verify-ca&connect_timeout=5"])
def test_production_accepts_a_remote_database_over_tls(query: str) -> None:
    assert make_settings(**PRODUCTION, database_url=REMOTE + query).app_env == "production"


@pytest.mark.parametrize("query", ["", "?sslmode=disable", "?sslmode=prefer", "?sslmode=allow", "?sslmode="])
def test_production_refuses_a_remote_database_without_tls(query: str) -> None:
    with pytest.raises(ValidationError) as refused:
        make_settings(**PRODUCTION, database_url=REMOTE + query)
    assert "sslmode=require" in str(refused.value)
    assert "S3cret" not in str(refused.value)  # the URL (and its password) is never echoed


def test_tls_is_not_required_outside_production_or_for_a_loopback_database() -> None:
    assert make_settings(database_url=REMOTE).app_env == "test"
    assert make_settings(**PRODUCTION, database_url="postgresql+psycopg://u:p@127.0.0.1:5432/x").app_env == "production"


def test_settings_errors_never_echo_the_database_password() -> None:
    """Phase 2.7: a refused configuration's error (logged at startup) carries no input values."""
    for overrides in ({"app_env": "production"},  # refused for another reason, with a short input
                      {"app_env": "production", "customer_auth_provider": "firebase", "firebase_project_id": "p"},
                      {"log_level": "LOUD"}):
        with pytest.raises(ValidationError) as refused:
            make_settings(**overrides, database_url="postgresql+psycopg://u:TopSecretPw@db.example:5432/e")
        assert "TopSecretPw" not in str(refused.value)
