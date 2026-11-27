"""M9c.3.2: migration drift validation against a disposable PostgreSQL 16.

    ECOHOMELY_TEST_POSTGRES_URL=postgresql+psycopg://e2e:e2e@127.0.0.1:55432/ecohomely_e2e \
        python scripts/ci/check_migration_drift.py

Steps, on a NEW database created for this run only:

1. `ECOHOMELY_TEST_POSTGRES_URL` must pass the existing fail-closed guard
   (`tests/disposable_db.check_disposable_url`: PostgreSQL driver, loopback
   host with an explicit port, no query parameters, a disposable database
   name, no redirecting libpq variables, not DATABASE_URL). Otherwise stop.
2. A uniquely named database `ecohomely_e2e_drift_<random>` is created on
   that server; its URL passes the same guard. The server must be
   PostgreSQL 16 (`--expect-major`).
3. On it: `alembic upgrade head`; the schema is compared with the ORM
   models (`alembic.autogenerate.compare_metadata`) and must match exactly;
   alembic_version must hold the single head.
4. `alembic downgrade base` must leave no application tables; then
   `alembic upgrade head` again and the comparison repeats.
5. The database created in step 2 — and only that exact name — is dropped,
   after re-verifying its name and the guard. Nothing else is created,
   altered or dropped; the existing migrations are only executed, never
   changed.

Exit 0 when there is no drift, 1 on drift or any failure, 2 when the target
cannot be proven disposable (nothing is touched then).
"""

import argparse
import re
import secrets
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from alembic import command  # noqa: E402
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

import app.db.models  # noqa: E402,F401  - registers every model on Base.metadata
from app.db.base import Base  # noqa: E402
from tests.disposable_db import ENV_VAR, UnsafeTestDatabase, check_disposable_url, disposable_postgres_url  # noqa: E402

DRIFT_NAME = re.compile(r"^ecohomely_e2e_drift_[0-9a-f]{12}$")


def _alembic_config(url: URL) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    config.attributes["configure_logger"] = False
    return config


def _verify_drift_target(url: URL, expected_name: str) -> None:
    """Fail closed unless [url] is exactly the database this run created."""
    if url.database != expected_name or not DRIFT_NAME.fullmatch(expected_name):
        raise UnsafeTestDatabase(f"database {url.database!r} is not the one created by this run.")
    check_disposable_url(url.render_as_string(hide_password=False))


def _diff(url: URL) -> list[object]:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            return list(compare_metadata(MigrationContext.configure(connection), Base.metadata))
    finally:
        engine.dispose()


def _scalar(url: URL, sql: str) -> object:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            return connection.execute(text(sql)).scalar()
    finally:
        engine.dispose()


def _tables(url: URL) -> set[str]:
    engine = create_engine(url, poolclass=NullPool)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--expect-major", type=int, default=16, help="required PostgreSQL major version")
    args = parser.parse_args(argv)

    try:
        raw = disposable_postgres_url()
    except UnsafeTestDatabase as exc:
        print(f"REFUSED: {exc}")
        return 2
    if raw is None:
        print(f"REFUSED: {ENV_VAR} is not set; a disposable PostgreSQL is required.")
        return 2

    admin_url = make_url(raw)
    name = f"ecohomely_e2e_drift_{secrets.token_hex(6)}"
    drift_url = admin_url.set(database=name)
    try:
        _verify_drift_target(drift_url, name)
    except UnsafeTestDatabase as exc:
        print(f"REFUSED: {exc}")
        return 2

    errors: list[str] = []
    head = ScriptDirectory.from_config(_alembic_config(drift_url)).get_current_head()
    admin = create_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    created = False
    try:
        with admin.connect() as connection:
            version = connection.execute(text("SHOW server_version_num")).scalar()
            major = int(version) // 10000
            print(f"server: PostgreSQL {major} (server_version_num {version}), host {admin_url.host}:"
                  f"{admin_url.port}")
            if major != args.expect_major:
                print(f"ERROR: expected PostgreSQL {args.expect_major}, found {major}")
                return 1
            connection.execute(text(f'CREATE DATABASE "{name}"'))
            created = True
        print(f"created disposable database {name}")

        if _scalar(drift_url, "SELECT current_database()") != name:
            raise UnsafeTestDatabase("connected database name does not match the created database.")

        config = _alembic_config(drift_url)
        for round_no in (1, 2):
            command.upgrade(config, "head")
            applied = _scalar(drift_url, "SELECT version_num FROM alembic_version")
            if applied != head:
                errors.append(f"round {round_no}: alembic_version is {applied}, expected {head}")
            diff = _diff(drift_url)
            print(f"round {round_no}: upgrade head -> {applied}; model/schema differences: {len(diff)}")
            for item in diff:
                errors.append(f"round {round_no}: drift: {item!r}")
            if round_no == 1:
                command.downgrade(config, "base")
                leftover = _tables(drift_url) - {"alembic_version"}
                print(f"round 1: downgrade base -> application tables left: {len(leftover)}")
                if leftover:
                    errors.append(f"downgrade base left tables: {', '.join(sorted(leftover))}")
    except UnsafeTestDatabase as exc:
        print(f"REFUSED: {exc}")
        errors.append("target verification failed")
    except Exception as exc:  # noqa: BLE001 - report every failure, then clean up
        errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        if created:
            try:
                _verify_drift_target(drift_url, name)
                with admin.connect() as connection:
                    connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
                print(f"dropped disposable database {name}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"could not drop {name}: {type(exc).__name__}: {exc}")
        admin.dispose()

    for error in errors:
        print(f"ERROR: {error}")
    print(f"head: {head}")
    print("RESULT: NO DRIFT" if not errors else "RESULT: FAILED")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
