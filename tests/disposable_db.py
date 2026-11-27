"""Phase 1.1: the fail-closed guard for tests that DROP and recreate tables.

Several tests and tools recreate the whole schema of the PostgreSQL database
they are given. They may only ever do that to an explicitly DISPOSABLE test
database, never to the development database (`DATABASE_URL`) or any other.

`ECOHOMELY_TEST_POSTGRES_URL` is accepted only when ALL of these hold:

- driver `postgresql` / `postgresql+psycopg`;
- the database name matches `ecohomely_test…` or `ecohomely_e2e…`
  (`DISPOSABLE_NAME`), so a disposable database is named as one;
- the host is loopback (`127.0.0.1`, `localhost`, `::1`) with an explicit port,
  and the URL has exactly one host and no query parameters (libpq options such
  as `host`, `hostaddr`, `port`, `dbname` or `service` could redirect it);
- no libpq environment variable that overrides the target is set
  (`PGHOSTADDR`, `PGSERVICE`, `PGSERVICEFILE`);
- it is not the database `DATABASE_URL` points at (environment or `.env`).

Anything else raises `UnsafeTestDatabase` before a connection is opened.
Validation only parses URLs; it never connects.
"""

import os
import re
from pathlib import Path

from sqlalchemy.engine import URL, Engine, make_url

ENV_VAR = "ECOHOMELY_TEST_POSTGRES_URL"
DISPOSABLE_NAME = re.compile(r"^ecohomely_(?:test|e2e)(?:_[a-z0-9]+)*$")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
POSTGRES_DRIVERS = frozenset({"postgresql", "postgresql+psycopg"})
OVERRIDING_LIBPQ_ENV = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")
BACKEND_ROOT = Path(__file__).resolve().parents[1]

HOW_TO = (
    "Point ECOHOMELY_TEST_POSTGRES_URL at a throwaway PostgreSQL whose database is named "
    "ecohomely_test* or ecohomely_e2e*, on a loopback host with an explicit port and no query "
    "parameters, e.g.\n"
    "  docker run -d --rm --name ecohomely-phase1-test-pg -e POSTGRES_USER=e2e -e POSTGRES_PASSWORD=e2e "
    "-e POSTGRES_DB=ecohomely_e2e -p 127.0.0.1:55432:5432 --tmpfs /var/lib/postgresql/data:rw postgres:16\n"
    "  ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e\n"
    "See docs/phase1_integration_testing.md. Never use the development database."
)


class UnsafeTestDatabase(RuntimeError):
    """A destructive test was pointed at a database that is not provably disposable."""

    def __init__(self, problem: str) -> None:
        super().__init__(f"Refusing to drop/recreate tables: {problem}\n{HOW_TO}")


def _target(url: URL) -> tuple[str, int | None, str | None]:
    host = (url.host or "").lower()
    return ("127.0.0.1" if host == "localhost" else host, url.port, url.database)


def shared_database_urls(env_file: Path | None = None) -> list[str]:
    """The development database URL(s): `DATABASE_URL` from the environment
    and from the backend's `.env`. Read only to refuse them; never printed."""
    urls = [os.environ["DATABASE_URL"]] if os.environ.get("DATABASE_URL") else []
    env_file = env_file or BACKEND_ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "DATABASE_URL" and value.strip():
                urls.append(value.strip().strip('"').strip("'"))
    return urls


def check_disposable_url(raw: str, *, shared_urls: list[str] | None = None,
                         environ: dict[str, str] | None = None) -> str:
    """Returns [raw] if it names a disposable PostgreSQL test database; raises
    `UnsafeTestDatabase` otherwise. Parses only — never connects."""
    environ = dict(os.environ) if environ is None else environ
    try:
        url = make_url(raw)
    except Exception:  # noqa: BLE001 - any unparsable URL is ambiguous
        raise UnsafeTestDatabase("the URL cannot be parsed.") from None
    if url.drivername not in POSTGRES_DRIVERS:
        raise UnsafeTestDatabase(f"driver {url.drivername!r} is not PostgreSQL.")
    if url.query:
        raise UnsafeTestDatabase("query parameters are not allowed (they can redirect the connection).")
    if not url.host or "," in url.host:
        raise UnsafeTestDatabase("exactly one explicit host is required.")
    if url.host.lower() not in LOOPBACK_HOSTS:
        raise UnsafeTestDatabase("the host must be loopback (127.0.0.1, localhost or ::1).")
    if url.port is None:
        raise UnsafeTestDatabase("an explicit port is required.")
    if not url.database or not DISPOSABLE_NAME.fullmatch(url.database):
        raise UnsafeTestDatabase(
            f"database {url.database!r} is not named as disposable (ecohomely_test* / ecohomely_e2e*).")
    overriding = [name for name in OVERRIDING_LIBPQ_ENV if environ.get(name)]
    if overriding:
        raise UnsafeTestDatabase(f"{', '.join(overriding)} is set and could redirect the connection.")
    for shared in shared_database_urls() if shared_urls is None else shared_urls:
        try:
            if _target(make_url(shared)) == _target(url):
                raise UnsafeTestDatabase("it is the development database (DATABASE_URL).")
        except UnsafeTestDatabase:
            raise
        except Exception:  # noqa: BLE001 - an unparsable DATABASE_URL cannot match
            continue
    return raw


def disposable_postgres_url() -> str | None:
    """`ECOHOMELY_TEST_POSTGRES_URL` when set and disposable; None when unset
    (PostgreSQL tests then skip); raises when set to anything else."""
    raw = os.environ.get(ENV_VAR, "").strip()
    return check_disposable_url(raw) if raw else None


def assert_disposable(engine: Engine) -> None:
    """Call immediately before dropping or recreating tables. SQLite (the
    per-test temporary files and in-memory databases) is always disposable;
    PostgreSQL must pass `check_disposable_url`; anything else is refused."""
    if engine.dialect.name == "sqlite":
        return
    if engine.dialect.name != "postgresql":
        raise UnsafeTestDatabase(f"dialect {engine.dialect.name!r} is not a test database.")
    check_disposable_url(engine.url.render_as_string(hide_password=False))
