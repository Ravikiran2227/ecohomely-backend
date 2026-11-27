"""Phase 1.1: the disposable-database guard (`tests/disposable_db.py`).

Every check here PARSES URLs only. The refusal of the destructive helpers is
exercised with a URL on 127.0.0.1 port 1 (nothing listens there), so even a
broken guard could not reach a real database — and the guard must raise
before the engine ever connects.
"""

from pathlib import Path

import pytest

from app.db.session import Database
from tests.contract.scenario import record
from tests.disposable_db import (
    ENV_VAR, UnsafeTestDatabase, assert_disposable, check_disposable_url, disposable_postgres_url,
    shared_database_urls,
)
from tests.test_e2e_booking_lifecycle import _schema

SAFE = "postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e"
DEV = "postgresql+psycopg://user:secret@127.0.0.1:5432/ecohomely"


def check(url: str, *, shared: list[str] | None = None, environ: dict[str, str] | None = None) -> str:
    return check_disposable_url(url, shared_urls=[DEV] if shared is None else shared, environ=environ or {})


@pytest.mark.parametrize("url", [
    SAFE,
    "postgresql://e2e:e2e@localhost:55432/ecohomely_test",
    "postgresql+psycopg://e2e@[::1]:6543/ecohomely_test_ci_1",
    "postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e_phase1",
])
def test_disposable_databases_are_accepted(url: str) -> None:
    assert check(url) == url


@pytest.mark.parametrize(("url", "problem"), [
    # Shared / non-disposable names, including the development database itself.
    (DEV, "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/postgres", "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_dev", "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/template1", "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/my_ecohomely_test", "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_testing", "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ECOHOMELY_TEST", "not named as disposable"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432", "not named as disposable"),
    # Ambiguous connection configuration.
    ("postgresql+psycopg://e2e:e2e@127.0.0.1/ecohomely_e2e", "explicit port"),
    ("postgresql+psycopg://e2e:e2e@/ecohomely_e2e?host=/var/run/postgresql", "query parameters"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e?host=10.0.0.5", "query parameters"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e?service=shared", "query parameters"),
    ("postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e?options=-csearch_path%3Dx", "query parameters"),
    ("postgresql+psycopg://e2e:e2e@db.internal:5432/ecohomely_e2e", "loopback"),
    ("postgresql+psycopg://e2e:e2e@10.0.0.5:55432/ecohomely_e2e", "loopback"),
    # Not PostgreSQL / not a URL.
    ("sqlite:///ecohomely_e2e.db", "not PostgreSQL"),
    ("mysql://e2e:e2e@127.0.0.1:3306/ecohomely_e2e", "not PostgreSQL"),
    ("not a url", "cannot be parsed"),
])
def test_everything_else_is_refused(url: str, problem: str) -> None:
    with pytest.raises(UnsafeTestDatabase, match=problem):
        check(url)


@pytest.mark.parametrize("variable", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"])
def test_libpq_environment_overrides_are_refused(variable: str) -> None:
    with pytest.raises(UnsafeTestDatabase, match=variable):
        check(SAFE, environ={variable: "x"})


def test_the_development_database_is_refused_even_if_named_like_a_test_one() -> None:
    shared = "postgresql+psycopg://user:secret@localhost:55432/ecohomely_e2e"  # same target as SAFE
    with pytest.raises(UnsafeTestDatabase, match="development database"):
        check(SAFE, shared=[shared])


def test_the_configured_development_database_url_is_refused() -> None:
    """The backend's own `DATABASE_URL` (environment / `.env`), parsed only —
    never connected to, never printed."""
    shared = shared_database_urls()
    if not shared:
        pytest.skip("no DATABASE_URL configured on this machine")
    for url in shared:
        with pytest.raises(UnsafeTestDatabase):
            check_disposable_url(url, environ={})


def test_shared_urls_are_read_from_the_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text('LOG_LEVEL=INFO\nDATABASE_URL="postgresql+psycopg://u:p@127.0.0.1:5432/ecohomely"\n',
                        encoding="utf-8")
    assert "postgresql+psycopg://u:p@127.0.0.1:5432/ecohomely" in shared_database_urls(env_file)


def test_the_message_explains_the_configuration() -> None:
    with pytest.raises(UnsafeTestDatabase) as error:
        check(DEV)
    message = str(error.value)
    assert ENV_VAR in message and "ecohomely_e2e" in message and "Never use the development database" in message
    assert "secret" not in message  # credentials are never echoed


def test_the_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert disposable_postgres_url() is None  # unset: PostgreSQL tests skip
    monkeypatch.setenv(ENV_VAR, "postgresql+psycopg://e2e:e2e@127.0.0.1:1/ecohomely")
    with pytest.raises(UnsafeTestDatabase):
        disposable_postgres_url()
    monkeypatch.setenv(ENV_VAR, "postgresql+psycopg://e2e:e2e@127.0.0.1:1/ecohomely_e2e")
    assert disposable_postgres_url() == "postgresql+psycopg://e2e:e2e@127.0.0.1:1/ecohomely_e2e"


# --- The destructive helpers refuse BEFORE connecting -------------------------------------------

UNSAFE_UNREACHABLE = "postgresql+psycopg://e2e:e2e@127.0.0.1:1/ecohomely"  # nothing listens on port 1


@pytest.fixture
def unsafe_database() -> Database:
    database = Database(UNSAFE_UNREACHABLE)
    yield database
    database.dispose()


def _never_connected(database: Database) -> None:
    assert database.engine.pool.checkedout() == 0
    assert database.engine.pool.checkedin() == 0  # no connection was ever opened


def test_assert_disposable_refuses_without_connecting(unsafe_database: Database) -> None:
    with pytest.raises(UnsafeTestDatabase):
        assert_disposable(unsafe_database.engine)
    _never_connected(unsafe_database)


def test_the_e2e_schema_reset_refuses_without_connecting(unsafe_database: Database) -> None:
    with pytest.raises(UnsafeTestDatabase):
        _schema(unsafe_database)
    _never_connected(unsafe_database)


def test_the_contract_recording_refuses_without_connecting(unsafe_database: Database) -> None:
    with pytest.raises(UnsafeTestDatabase):
        record(unsafe_database)
    _never_connected(unsafe_database)


def test_sqlite_test_databases_stay_allowed(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'any.db'}")
    assert_disposable(database.engine)
    database.dispose()
