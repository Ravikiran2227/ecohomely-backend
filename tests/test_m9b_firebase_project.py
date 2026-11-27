"""M9b (Owner decision D5, strict): each deployment environment verifies
customer and worker sign-in against exactly one Firebase project.

F-1 (R1 identity build step 2, 17 Nov 2026): the project ids are the ones
recorded in M0 (handover §13 F-1). No staging project is assigned yet
(handover §21 item 25), so staging is refused until one is recorded.

| APP_ENV              | DEPLOYMENT_ENV          | FIREBASE_PROJECT_ID (+ WORKER_FIREBASE_PROJECT_ID) |
| -------------------- | ----------------------- | ------------------- |
| development / test   | unset or `development`  | `ecohomely-dev-4e198` (when Firebase is configured) |
| production           | `staging`               | none assigned: REFUSED |
| production           | `production`            | `ecohomely-app`     |

Everything else is REFUSED by `python -m app.core.config_check`, in
particular the development project with APP_ENV=production, and (by
`Settings` itself, at startup too) the production project outside
APP_ENV=production. The former names `ecohomely-dev`, `ecohomely-staging`
and `ecohomely-prod` are not recognised."""

import itertools

import pytest

from app.core import config_check
from app.core.config import PRODUCTION_FIREBASE_PROJECT_ID
from tests.conftest import PRODUCTION_SETTINGS

PROD_DB = "postgresql+psycopg://ecohomely:not-a-real-password@db.internal.example:5432/ecohomely?sslmode=require"
DEV_DB = "postgresql+psycopg://u:not-a-real-password@127.0.0.1:5432/x"
DEV_PROJECT = "ecohomely-dev-4e198"
PROD_PROJECT = "ecohomely-app"
CLEARED = list(PRODUCTION_SETTINGS) + ["database_url", "app_env", "api_docs_enabled", "hsts_max_age_seconds",
                                       "service_area_enforcement_enabled", "forwarded_allow_ips",
                                       "deployment_env", "customer_auth_provider", "firebase_project_id",
                                       "worker_auth_provider", "worker_firebase_project_id",
                                       "firebase_accepted_signin_kinds", "worker_firebase_accepted_signin_kinds",
                                       "firebase_check_revoked"]
PROJECTS = [DEV_PROJECT, PROD_PROJECT, "ecohomely-dev", "ecohomely-staging", "ecohomely-prod", "some-other-project"]
DEPLOYMENTS = [None, "development", "staging", "production"]
VALID = {
    ("development", None, DEV_PROJECT),
    ("development", "development", DEV_PROJECT),
    ("production", "production", PROD_PROJECT),
}


def _env(monkeypatch: pytest.MonkeyPatch, values: dict[str, object]) -> None:
    for key in CLEARED:
        monkeypatch.delenv(key.upper(), raising=False)
    for key, value in values.items():
        if value is not None:
            monkeypatch.setenv(key.upper(), str(value).lower() if isinstance(value, bool) else str(value))


def _configure(monkeypatch: pytest.MonkeyPatch, app_env: str, deployment: str | None, project: str | None,
               auth: str = "firebase", worker_project: str | None = PROD_PROJECT) -> None:
    """Production: the worker project is the production project unless a
    test says otherwise, so each case isolates one refusal."""
    if app_env == "production":
        base: dict[str, object] = {**PRODUCTION_SETTINGS, "database_url": PROD_DB,
                                   "worker_firebase_project_id": worker_project}
    else:
        base = {"app_env": app_env, "database_url": DEV_DB, "customer_auth_provider": auth}
    _env(monkeypatch, {**base, "deployment_env": deployment, "firebase_project_id": project})


def _check() -> config_check.Report:
    return config_check.check({"FORWARDED_ALLOW_IPS": "10.0.0.0/16"}, env_file=None)


def _project_errors(report: config_check.Report) -> list[str]:
    return [e for e in report.errors if "FIREBASE_PROJECT_ID" in e or "DEPLOYMENT_ENV" in e]


def test_the_mapping() -> None:
    assert config_check.DEV_FIREBASE_PROJECT_ID == DEV_PROJECT
    assert PRODUCTION_FIREBASE_PROJECT_ID == PROD_PROJECT
    assert config_check.FIREBASE_PROJECTS == {"development": DEV_PROJECT, "staging": None, "production": PROD_PROJECT}


# --- Every combination of APP_ENV x DEPLOYMENT_ENV x FIREBASE_PROJECT_ID -------------------------


@pytest.mark.parametrize(("app_env", "deployment", "project"),
                         list(itertools.product(["development", "production"], DEPLOYMENTS, PROJECTS)))
def test_every_combination(monkeypatch: pytest.MonkeyPatch, app_env: str, deployment: str | None,
                           project: str) -> None:
    _configure(monkeypatch, app_env, deployment, project)
    report = _check()
    if (app_env, deployment, project) in VALID:
        assert report.ok, report.render()
        assert _project_errors(report) == []
    else:
        assert not report.ok
        assert len(_project_errors(report)) == 1, report.render()
        assert "RESULT: REFUSED" in report.render()


# --- The specific refusals --------------------------------------------------------------------------


def test_production_never_accepts_the_development_project(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", "production", DEV_PROJECT)
    assert _project_errors(_check()) == [
        f"FIREBASE_PROJECT_ID must not be the development project {DEV_PROJECT} when APP_ENV=production: "
        f"the production deployment uses {PROD_PROJECT}"]


def test_production_checks_the_worker_project_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", "production", PROD_PROJECT, worker_project=DEV_PROJECT)
    assert _project_errors(_check()) == [
        f"WORKER_FIREBASE_PROJECT_ID must not be the development project {DEV_PROJECT} when APP_ENV=production: "
        f"the production deployment uses {PROD_PROJECT}"]
    _configure(monkeypatch, "production", "production", PROD_PROJECT, worker_project="ecohomely-prod")
    assert _project_errors(_check()) == [
        f"WORKER_FIREBASE_PROJECT_ID must be {PROD_PROJECT} for DEPLOYMENT_ENV=production"]


@pytest.mark.parametrize("project", [PROD_PROJECT, DEV_PROJECT, "ecohomely-staging"])
def test_staging_is_refused_until_a_project_is_assigned(monkeypatch: pytest.MonkeyPatch, project: str) -> None:
    _configure(monkeypatch, "production", "staging", project, worker_project=project)
    report = _check()
    assert _project_errors(report) == [config_check.STAGING_UNASSIGNED]
    assert "deployment environment: staging (Firebase project must be UNASSIGNED)" in report.render()


@pytest.mark.parametrize("project", ["ecohomely-prod", "ecohomely-staging", "some-other-project"])
def test_production_needs_its_own_project(monkeypatch: pytest.MonkeyPatch, project: str) -> None:
    _configure(monkeypatch, "production", "production", project)
    assert _project_errors(_check()) == [f"FIREBASE_PROJECT_ID must be {PROD_PROJECT} for DEPLOYMENT_ENV=production"]


def test_production_must_name_its_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", None, PROD_PROJECT)
    assert _project_errors(_check()) == [
        "DEPLOYMENT_ENV must be set to staging or production when APP_ENV=production "
        "(it selects the Firebase project)"]
    _configure(monkeypatch, "production", "development", PROD_PROJECT)
    assert _project_errors(_check()) == ["DEPLOYMENT_ENV=development cannot run with APP_ENV=production"]


@pytest.mark.parametrize("deployment", ["staging", "production"])
def test_development_cannot_claim_staging_or_production(monkeypatch: pytest.MonkeyPatch, deployment: str) -> None:
    _configure(monkeypatch, "development", deployment, DEV_PROJECT)
    assert _project_errors(_check()) == [f"DEPLOYMENT_ENV={deployment} needs APP_ENV=production"]


@pytest.mark.parametrize("value", ["prod", "dev", "Production", "STAGING", "uat", "live"])
def test_only_exact_deployment_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _configure(monkeypatch, "production", value, PROD_PROJECT)
    assert _project_errors(_check()) == ["DEPLOYMENT_ENV must be development, staging or production"]


@pytest.mark.parametrize("project", ["ECOHOMELY-APP", "ecohomely-app-1", "ecohomely-app.example"])
def test_only_the_exact_project_id(monkeypatch: pytest.MonkeyPatch, project: str) -> None:
    _configure(monkeypatch, "production", "production", project)
    assert _project_errors(_check()) == [f"FIREBASE_PROJECT_ID must be {PROD_PROJECT} for DEPLOYMENT_ENV=production"]


def test_surrounding_whitespace_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", " production ", f" {PROD_PROJECT} ")
    report = _check()
    assert _project_errors(report) == [], report.render()


# --- The production project never runs outside production (Settings, startup too) ----------------------


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_the_production_project_is_refused_outside_production(monkeypatch: pytest.MonkeyPatch,
                                                              app_env: str) -> None:
    _configure(monkeypatch, app_env, None, PROD_PROJECT)
    errors = _project_errors(_check())
    assert len(errors) == 1 and "must not be the production Firebase project ecohomely-app" in errors[0], errors


# --- Development ------------------------------------------------------------------------------------


def test_development_with_dev_sign_in_needs_no_project(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "development", None, None, auth="dev")
    report = _check()
    assert report.ok, report.render()
    assert f"deployment environment: development (Firebase project must be {DEV_PROJECT})" in report.render()


def test_development_with_dev_sign_in_still_rejects_a_wrong_project(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "development", None, "ecohomely-dev", auth="dev")
    assert _project_errors(_check()) == [
        f"FIREBASE_PROJECT_ID must be {DEV_PROJECT} for DEPLOYMENT_ENV=development"]


def test_the_test_environment_is_development(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "test", None, DEV_PROJECT)
    assert _check().ok
    _configure(monkeypatch, "test", None, "ecohomely-staging")
    assert _project_errors(_check()) == [
        f"FIREBASE_PROJECT_ID must be {DEV_PROJECT} for DEPLOYMENT_ENV=development"]
    _configure(monkeypatch, "test", "staging", "ecohomely-staging")
    assert _project_errors(_check()) == ["DEPLOYMENT_ENV=staging needs APP_ENV=production"]


# --- Output and CLI ---------------------------------------------------------------------------------


def test_the_summary_names_the_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", "production", PROD_PROJECT)
    text = _check().render()
    assert f"deployment environment: production (Firebase project must be {PROD_PROJECT})" in text
    assert f"customer auth: firebase (project {PROD_PROJECT})" in text
    assert f"worker auth: firebase (project {PROD_PROJECT})" in text
    assert ("Firebase sign-in kinds: customer phone; worker phone (revocation check on sensitive routes: on)"
            in text)
    assert "RESULT: OK" in text


def test_the_summary_shows_each_api_s_sign_in_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    """R1-FU1: the Customer and Worker API settings are reported separately."""
    _configure(monkeypatch, "production", "production", PROD_PROJECT)
    monkeypatch.setenv("FIREBASE_ACCEPTED_SIGNIN_KINDS", "phone,custom")
    monkeypatch.setenv("WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS", "custom")
    text = _check().render()
    assert "Firebase sign-in kinds: customer phone, custom; worker custom" in text
    assert "RESULT: OK" in text


def test_production_without_the_worker_sign_in_kinds_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, "production", "production", PROD_PROJECT)
    monkeypatch.delenv("WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS")
    report = _check()
    assert not report.ok
    assert any("WORKER_FIREBASE_ACCEPTED_SIGNIN_KINDS must be set explicitly" in e for e in report.errors)


def test_refusals_print_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    for deployment, project in [("production", DEV_PROJECT), (None, PROD_PROJECT), ("prod", "x"),
                                ("staging", PROD_PROJECT)]:
        _configure(monkeypatch, "production", deployment, project)
        text = _check().render()
        assert "not-a-real-password" not in text and "db.internal.example" not in text
        assert "RESULT: REFUSED" in text


def test_cli_exit_codes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _configure(monkeypatch, "production", "production", DEV_PROJECT)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "10.0.0.0/16")
    assert config_check.main(["--no-env-file"]) == 1
    assert "RESULT: REFUSED" in capsys.readouterr().out
    monkeypatch.setenv("FIREBASE_PROJECT_ID", PROD_PROJECT)
    assert config_check.main(["--no-env-file"]) == 0
    assert "RESULT: OK" in capsys.readouterr().out
    monkeypatch.setenv("DEPLOYMENT_ENV", "staging")
    assert config_check.main(["--no-env-file"]) == 1
    assert "RESULT: REFUSED" in capsys.readouterr().out
