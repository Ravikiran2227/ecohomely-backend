"""Phase 2.9A: liveness (`/health`) vs readiness (`/ready`).

- `/health` stays 200 while the process runs, whatever the database does.
- `/ready` is 200 only when the database answers, its schema is at the
  migration head shipped with the code, and — with APP_ENV=production — the
  essential configuration is in place; 503 otherwise, naming the failed
  check. Unauthenticated; never echoes a URL, password, host or revision.

File-backed SQLite (migrated with Alembic) and unreachable databases only."""

import logging
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient

from app.api.health import migration_heads
from app.db.session import Database
from app.main import create_app
from tests.conftest import StubDatabase, make_settings
from tests.production_auth import create_production_app
from tests.test_evidence_migration import BACKEND_ROOT, _config

SECRET = "Sup3rS3cretPw"
UNREACHABLE_PG = f"postgresql+psycopg://ecohomely:{SECRET}@127.0.0.1:1/ecohomely"
PRODUCTION_CHECKS = {"worker_auth", "staff_auth", "evidence_storage", "evidence_required"}


def _migrated(tmp_path: Path, revision: str = "head") -> Database:
    url = f"sqlite:///{tmp_path / 'ready.db'}"
    command.upgrade(_config(url), revision)
    return Database(url)


def _get(app: Any, path: str) -> Any:
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.get(path)


def test_the_expected_schema_is_the_shipped_migration_head() -> None:
    from alembic.config import Config

    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    assert migration_heads() == frozenset(ScriptDirectory.from_config(config).get_heads()) == {
        "0067_customer_photo_audit"}  # T2 (REVIEW_S1): 0042 -> 0043; T S1-T3 -> 0044; S1-T4 -> 0045; S1-T5 -> 0046; S1-T6 -> 0047; ANL-RM-001 -> 0048; console -> 0049; C1 workspaces -> 0050; C1 parity B -> 0051; FIN-PAY-006 -> 0052; CUS-SUB-001 -> 0053; marketing roles -> 0054; agency register -> 0055; campaigns -> 0056; D13/D14 -> 0057; D13 calendar/leads -> 0058; D14 -> 0059; dynamic content -> 0060; coupons -> 0061; referrals -> 0062; D5/D6 -> 0063


def test_ready_when_the_database_is_migrated(tmp_path: Path) -> None:
    database = _migrated(tmp_path)
    response = _get(create_app(make_settings(), database=database), "/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok", "schema": "ok"}}
    database.dispose()


def test_not_ready_while_the_database_is_unavailable_but_still_alive(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(make_settings(), database=StubDatabase(reachable=False))
    with TestClient(app, raise_server_exceptions=False) as client:
        ready = client.get("/ready")
        assert ready.status_code == 503
        assert ready.json() == {"status": "not_ready", "checks": {"database": "unavailable", "schema": "unknown"}}
        live = client.get("/health")
        assert live.status_code == 200 and live.json() == {"status": "ok", "database": "unavailable"}


def test_an_unreachable_postgresql_is_not_ready_and_nothing_leaks(caplog: pytest.LogCaptureFixture) -> None:
    database = Database(UNREACHABLE_PG, connect_timeout_seconds=1)
    with caplog.at_level(logging.DEBUG):
        response = _get(create_app(make_settings(database_url=UNREACHABLE_PG), database=database), "/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"
    for leaked in (SECRET, "127.0.0.1", "psycopg", "postgresql", "ecohomely:"):
        assert leaked not in response.text
    assert SECRET not in caplog.text
    database.dispose()


@pytest.mark.parametrize("revision", [None, "0022_scope_changes"])
def test_not_ready_until_every_migration_has_run(tmp_path: Path, revision: str | None) -> None:
    if revision is None:  # tables exist (e.g. created by hand) but Alembic never ran
        database = Database(f"sqlite:///{tmp_path / 'unmigrated.db'}")
        from app.db.base import Base

        Base.metadata.create_all(database.engine)
    else:  # one migration behind the code
        database = _migrated(tmp_path, revision)
    response = _get(create_app(make_settings(), database=database), "/ready")
    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "ok", "schema": "not_migrated"}
    assert "0022" not in response.text and "0023" not in response.text  # no revision ids
    database.dispose()


def test_production_readiness_also_checks_the_essential_configuration(tmp_path: Path) -> None:
    database = _migrated(tmp_path)
    app = create_production_app(database)
    response = _get(app, "/ready")  # unauthenticated, in production too
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {
        "database": "ok", "schema": "ok", **{check: "ok" for check in PRODUCTION_CHECKS}}}

    # Defence in depth: should a dependency vanish at runtime, readiness says which.
    app.state.staff_verifier = None
    app.state.evidence_storage = None
    response = _get(app, "/ready")
    assert response.status_code == 503
    assert {k: v for k, v in response.json()["checks"].items() if v != "ok"} == {
        "staff_auth": "missing", "evidence_storage": "missing"}
    database.dispose()


def test_production_with_its_database_down_is_alive_but_not_ready() -> None:
    app = create_production_app(StubDatabase(reachable=False))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"
    assert {response.json()["checks"][check] for check in PRODUCTION_CHECKS} == {"ok"}
    for leaked in ("ecohomely-test", "ecohomelytest", "11111111-2222", "api://"):  # no configuration values
        assert leaked not in response.text
