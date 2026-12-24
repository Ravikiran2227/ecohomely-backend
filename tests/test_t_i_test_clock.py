"""T-I (E2E proof): the movable TEST CLOCK of a local server (`TEST_CLOCK_ENABLED=true`): move it forward, run a scheduler task on
it, never in production, absent unless enabled, and only for the development operator. In-process; no network."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.auth.dev_actors import DevActorAuthProvider
from app.auth.dev_provider import DevTokenAuthProvider
from app.core import clock
from app.db.session import Database
from app.main import create_app
from tests.conftest import bearer, make_settings, production_settings

OPS = bearer("dev-operations:ops-1")
URL = "/api/v1/dev/test-clock"


@pytest.fixture(autouse=True)
def _restore_clock() -> Iterator[None]:
    clock.set_clock_offset(timedelta(0))
    yield
    clock.set_clock_offset(timedelta(0))  # a module-level offset must never leak into another test


LOOPBACK = ("127.0.0.1", 50123)
LOOPBACK_URL = "http://127.0.0.1:8000"


def app_with(db: Database, *, client: tuple[str, int] = LOOPBACK, base_url: str = LOOPBACK_URL,
             **settings: object) -> TestClient:
    """H11: the test clock answers loopback clients addressing a loopback Host only, so the default client is one."""
    app = create_app(make_settings(**settings), database=db, auth_provider=DevTokenAuthProvider(),
                     actor_provider=DevActorAuthProvider())
    return TestClient(app, client=client, base_url=base_url, raise_server_exceptions=False)


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_the_clock_moves_forward_and_resets(seeded_database: Database) -> None:
    with app_with(seeded_database, test_clock_enabled=True) as client:
        start = client.get(URL, headers=OPS).json()
        assert start["offset_seconds"] == 0 and abs((parse(start["now"]) - datetime.now(UTC)).total_seconds()) < 5
        moved = client.post(URL, headers=OPS, json={"advance_seconds": 900}).json()
        assert moved["offset_seconds"] == 900
        assert 899 < (parse(moved["now"]) - parse(moved["real_now"])).total_seconds() < 901
        again = client.post(URL, headers=OPS, json={"advance_seconds": 300}).json()
        assert again["offset_seconds"] == 1200  # advances add up
        assert clock.get_now() - datetime.now(UTC) >= timedelta(seconds=1199)  # the server clock itself moved
        assert client.post(URL, headers=OPS, json={"reset": True}).json()["offset_seconds"] == 0
        for bad in ({"advance_seconds": -1}, {"advance_seconds": 10**9}, {"x": 1}, {"advance_seconds": "5"}):
            assert client.post(URL, headers=OPS, json=bad).status_code == 422, bad


def test_the_server_stamps_new_records_with_the_moved_clock(seeded_database: Database) -> None:
    """The offset is what `get_now` returns, so every route that stamps a time uses it."""
    with app_with(seeded_database, test_clock_enabled=True) as client:
        client.post(URL, headers=OPS, json={"advance_seconds": 7 * 24 * 3600})
        status = client.get(URL, headers=OPS).json()
        assert parse(status["now"]) - parse(status["real_now"]) >= timedelta(days=7, seconds=-1)  # the two clocks are read apart


def test_a_scheduler_task_runs_on_the_test_clock(seeded_database: Database) -> None:
    with app_with(seeded_database, test_clock_enabled=True) as client:
        run = client.post(f"{URL}/run/offer_expiry", headers=OPS)
        assert run.status_code == 200, run.text
        body = run.json()
        assert body["task"] == "offer_expiry" and body["exit_code"] == 0 and body["report"]["status"] == "ok"
        assert client.post(f"{URL}/run/nonsense", headers=OPS).status_code == 404
        disabled = client.post(f"{URL}/run/auto_dispatch", headers=OPS)  # INSTANT_AUTO_DISPATCH_ENABLED is off
        assert disabled.status_code == 409 and disabled.json()["error"]["details"]["reason"] == "task_disabled"


def test_the_routes_need_the_flag_and_the_operator(seeded_database: Database) -> None:
    with app_with(seeded_database) as client:  # flag off: the routes do not exist
        assert client.get(URL, headers=OPS).status_code == 404
    with app_with(seeded_database, test_clock_enabled=True) as client:
        assert client.get(URL).status_code == 401
        assert client.get(URL, headers=bearer("dev-customer-account:cust-1001")).status_code in (401, 403)


def test_production_refuses_the_test_clock() -> None:
    with pytest.raises(ValidationError, match="TEST_CLOCK_ENABLED must be false when APP_ENV=production"):
        production_settings(test_clock_enabled=True)
    assert production_settings().test_clock_enabled is False


# --- REVIEW_S1 H11: development/test on loopback only ---------------------------------------------------------------


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.5", "::", "api.example.test"])
def test_settings_refuse_the_test_clock_on_a_non_loopback_api_host(host: str) -> None:
    with pytest.raises(ValidationError, match="TEST_CLOCK_ENABLED needs API_HOST to be a loopback address"):
        make_settings(test_clock_enabled=True, api_host=host)
    assert make_settings(api_host=host).test_clock_enabled is False  # the flag off: any host is fine


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_settings_accept_the_test_clock_on_loopback_in_development_and_test(host: str) -> None:
    for app_env in ("development", "test"):
        assert make_settings(test_clock_enabled=True, api_host=host, app_env=app_env).test_clock_enabled is True


def _clock_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in ("DEPLOYMENT_ENV", "TEST_CLOCK_ENABLED", "APP_ENV", "API_HOST", "DATABASE_URL", "STAFF_AUTH_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    base = {"APP_ENV": "development", "TEST_CLOCK_ENABLED": "true", "API_HOST": "127.0.0.1",
            "DATABASE_URL": "postgresql+psycopg://u:not-a-real-password@127.0.0.1:5432/x"}
    for name, value in {**base, **values}.items():
        monkeypatch.setenv(name, value)


def test_config_check_accepts_the_test_clock_only_for_the_local_development_profile(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import config_check

    _clock_env(monkeypatch)
    report = config_check.check({}, env_file=None)
    assert report.ok, report.errors
    assert "test clock (/dev/test-clock): ON" in report.lines


def test_config_check_refuses_the_test_clock_outside_the_development_deployment(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import config_check

    _clock_env(monkeypatch, DEPLOYMENT_ENV="staging")  # an unknown deployment (staging needs APP_ENV=production)
    errors = config_check.check({}, env_file=None).errors
    assert "TEST_CLOCK_ENABLED is allowed only for DEPLOYMENT_ENV=development (APP_ENV development or test)" in errors


def test_config_check_refuses_the_test_clock_with_a_remote_database(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import config_check

    _clock_env(monkeypatch, DATABASE_URL="postgresql+psycopg://u:not-a-real-password@db.example.test:5432/x")
    report = config_check.check({}, env_file=None)
    assert not report.ok and any("TEST_CLOCK_ENABLED needs a loopback database" in e for e in report.errors)
    assert "db.example.test" not in report.render() and "not-a-real-password" not in report.render()


def test_config_check_refuses_the_test_clock_on_a_non_loopback_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import config_check

    _clock_env(monkeypatch, API_HOST="0.0.0.0")
    report = config_check.check({}, env_file=None)  # refused by Settings first: the report carries its message
    assert not report.ok and any("TEST_CLOCK_ENABLED needs API_HOST to be a loopback address" in e
                                 for e in report.errors), report.errors
    # APP_ENV=production: `test_production_refuses_the_test_clock` (Settings) and the next test (config_check alone).


def test_config_check_refuses_even_if_a_settings_validator_were_missing() -> None:
    """Fail closed twice: `_test_clock_errors` alone refuses each case (settings copied without validation)."""
    from app.core.config_check import _test_clock_errors

    local = make_settings(test_clock_enabled=True, app_env="development",
                          database_url="postgresql+psycopg://u:p@127.0.0.1:5432/x")
    assert _test_clock_errors(local, "development") == []
    assert _test_clock_errors(local.model_copy(update={"test_clock_enabled": False}), None) == []
    for update, deployment, expected in (
            ({}, "production", "allowed only for DEPLOYMENT_ENV=development"),
            ({}, None, "allowed only for DEPLOYMENT_ENV=development"),
            ({"app_env": "production"}, "development", "allowed only for DEPLOYMENT_ENV=development"),
            ({"api_host": "0.0.0.0"}, "development", "needs API_HOST on a loopback address"),
            ({"database_url": "postgresql+psycopg://u:p@db.example.test:5432/x"}, "development",
             "needs a loopback database")):
        errors = _test_clock_errors(local.model_copy(update=update), deployment)
        assert any(expected in e for e in errors), (update, deployment, errors)


def test_the_routes_answer_loopback_clients_and_loopback_hosts_only(seeded_database: Database) -> None:
    with app_with(seeded_database, client=("203.0.113.9", 4000), test_clock_enabled=True) as remote:
        refused = remote.post(URL, headers=OPS, json={"advance_seconds": 900})
        assert refused.status_code == 403 and refused.json()["error"]["details"]["reason"] == "loopback_only"
        assert remote.post(f"{URL}/run/offer_expiry", headers=OPS).status_code == 403
    with app_with(seeded_database, base_url="http://rebound.example.test:8000", test_clock_enabled=True) as rebound:
        refused = rebound.get(URL, headers=OPS)  # a loopback client, but the browser addressed another site's name
        assert refused.status_code == 403 and refused.json()["error"]["details"]["reason"] == "host_not_allowed"
    with app_with(seeded_database, client=("::1", 4000), base_url="http://[::1]:8000",
                  test_clock_enabled=True) as v6:
        assert v6.get(URL, headers=OPS).status_code == 200
    assert clock.clock_offset() == timedelta(0)  # nothing refused moved the clock


def test_the_routes_recheck_the_running_app(seeded_database: Database) -> None:
    """Even if a production-like app carried the router, it answers 404 (the flag and APP_ENV are re-checked)."""
    with app_with(seeded_database, test_clock_enabled=True) as client:
        client.app.state.settings = client.app.state.settings.model_copy(update={"app_env": "production"})
        assert client.post(URL, headers=OPS, json={"advance_seconds": 900}).status_code == 404
        client.app.state.settings = client.app.state.settings.model_copy(
            update={"app_env": "development", "test_clock_enabled": False})
        assert client.get(URL, headers=OPS).status_code == 404
    assert clock.clock_offset() == timedelta(0)
