"""F-2 (FIN-PAY-002): live-mode Razorpay keys are refused outside production.

`Settings` refuses a `rzp_live_` key id whenever APP_ENV is not production
(startup), whichever payment provider is selected. `config_check` also
refuses it for any deployment other than `production`, which covers staging
(it runs with APP_ENV=production). Every key here is a fake test value; the
refusal messages never echo the key id."""

import pytest
from pydantic import ValidationError

from app.core import config_check
from app.core.config import is_razorpay_live_key_id
from tests.conftest import PRODUCTION_SETTINGS, make_settings, production_settings

LIVE_ID = "rzp_live_FAKEKEYID000"
TEST_ID = "rzp_test_FAKEKEYID000"
SECRETS = {"razorpay_key_secret": "fake-key-secret-not-real", "razorpay_webhook_secret": "fake-webhook-not-real"}
PROD_DB = "postgresql+psycopg://ecohomely:not-a-real-password@db.internal.example:5432/ecohomely?sslmode=require"
DEV_DB = "postgresql+psycopg://u:not-a-real-password@127.0.0.1:5432/x"
CLEARED = [*PRODUCTION_SETTINGS, "database_url", "app_env", "deployment_env", "razorpay_key_id",
           "razorpay_key_secret", "razorpay_webhook_secret", "payment_provider", "razorpay_mode", "hsts_max_age_seconds",
           "customer_auth_provider", "firebase_project_id", "api_docs_enabled", "forwarded_allow_ips"]


@pytest.mark.parametrize("key_id, expected", [
    (LIVE_ID, True), ("RZP_LIVE_ABC", True), ("  rzp_live_abc  ", True), ("Rzp_Live_x", True),
    (TEST_ID, False), ("rzp_test_abc", False), ("", False), (None, False), ("live_rzp_abc", False),
])
def test_live_key_detection(key_id: str | None, expected: bool) -> None:
    assert is_razorpay_live_key_id(key_id) is expected


@pytest.mark.parametrize("app_env", ["development", "test"])
@pytest.mark.parametrize("provider", ["razorpay", "mock"])
def test_startup_refuses_a_live_key_outside_production(app_env: str, provider: str) -> None:
    with pytest.raises(ValidationError, match="live-mode Razorpay keys are refused") as error:
        make_settings(app_env=app_env, payment_provider=provider, razorpay_key_id=LIVE_ID, **SECRETS)
    assert LIVE_ID not in str(error.value) and SECRETS["razorpay_key_secret"] not in str(error.value)


@pytest.mark.parametrize("key_id", ["RZP_LIVE_ABC", "  rzp_live_abc  "])
def test_startup_refusal_is_case_and_whitespace_insensitive(key_id: str) -> None:
    with pytest.raises(ValidationError, match="live-mode Razorpay keys are refused"):
        make_settings(razorpay_key_id=key_id)


def test_startup_refuses_a_live_key_even_without_a_secret() -> None:
    with pytest.raises(ValidationError, match="live-mode Razorpay keys are refused"):
        make_settings(razorpay_key_id=LIVE_ID)


def test_startup_accepts_test_keys_and_no_key_outside_production() -> None:
    assert make_settings(payment_provider="razorpay", razorpay_key_id=TEST_ID, **SECRETS).razorpay_key_id == TEST_ID
    assert make_settings().razorpay_key_id is None


def test_startup_accepts_a_live_key_in_production() -> None:
    settings = production_settings(payment_provider="razorpay", razorpay_key_id=LIVE_ID, razorpay_mode="live", **SECRETS)
    assert settings.razorpay_key_id == LIVE_ID


# --- config_check ------------------------------------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch, values: dict[str, object]) -> None:
    for key in CLEARED:
        monkeypatch.delenv(key.upper(), raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key.upper(), str(value).lower() if isinstance(value, bool) else str(value))


def _check() -> config_check.Report:
    return config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, env_file=None)


def _production(deployment: str, key_id: str) -> dict[str, object]:
    return {**PRODUCTION_SETTINGS, "database_url": PROD_DB, "worker_firebase_project_id": "ecohomely-app",
            "firebase_project_id": "ecohomely-app", "deployment_env": deployment,
            "payment_provider": "razorpay", "razorpay_key_id": key_id, "razorpay_mode": "live", **SECRETS}


def test_config_check_refuses_a_live_key_in_development(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, {"app_env": "development", "database_url": DEV_DB, "razorpay_key_id": LIVE_ID})
    report = _check()
    assert not report.ok
    assert any("live-mode Razorpay keys are refused" in e for e in report.errors)
    assert LIVE_ID not in report.render()


def test_config_check_refuses_a_live_key_for_staging(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, _production("staging", LIVE_ID))
    report = _check()
    assert not report.ok
    assert any("allowed only for DEPLOYMENT_ENV=production" in e and "staging" in e for e in report.errors)
    assert LIVE_ID not in report.render()


def test_config_check_accepts_a_test_key_in_development(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, {"app_env": "development", "database_url": DEV_DB, "razorpay_key_id": TEST_ID,
                       "customer_auth_provider": "dev"})
    report = _check()
    assert not any("Razorpay" in e for e in report.errors)


def test_config_check_allows_a_live_key_for_production(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, _production("production", LIVE_ID))
    report = _check()
    assert not any("Razorpay" in e for e in report.errors), report.errors
    assert report.ok, report.errors


# --- explicit mode setting (T-M1a) -------------------------------------------------------------------------------


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_startup_refuses_mode_live_outside_production(app_env: str) -> None:
    with pytest.raises(ValidationError, match="live-mode Razorpay keys are refused"):
        make_settings(app_env=app_env, razorpay_mode="live")
    with pytest.raises(ValidationError, match="live-mode Razorpay keys are refused"):
        make_settings(app_env=app_env, razorpay_mode="live", razorpay_key_id=TEST_ID)


def test_the_mode_must_agree_with_the_key_prefix() -> None:
    with pytest.raises(ValidationError, match="does not match the RAZORPAY_KEY_ID prefix"):
        make_settings(razorpay_mode="test", razorpay_key_id="rzp_other_x")
    with pytest.raises(ValidationError, match="does not match the RAZORPAY_KEY_ID prefix"):
        production_settings(razorpay_mode="live", razorpay_key_id=TEST_ID)
    assert make_settings(razorpay_mode="test", razorpay_key_id=TEST_ID).razorpay_mode == "test"
    assert make_settings(razorpay_mode="test").razorpay_mode == "test"  # a mode alone is fine outside production


def test_production_may_leave_the_mode_unset() -> None:
    settings = production_settings(payment_provider="razorpay", razorpay_key_id=TEST_ID, **SECRETS)
    assert settings.razorpay_mode is None  # not required; when set it must match the key (tested above)


def test_config_check_refuses_mode_live_for_staging_and_development(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, {"app_env": "development", "database_url": DEV_DB, "razorpay_mode": "live"})
    assert any("live-mode Razorpay keys" in e for e in _check().errors)
    _env(monkeypatch, {**_production("staging", LIVE_ID)})
    assert any("allowed only for DEPLOYMENT_ENV=production" in e for e in _check().errors)