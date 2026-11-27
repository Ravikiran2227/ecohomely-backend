"""Phase 8B-1: migration 0014 (nullable `jobs.package_id`, `package_version`,
`quantity`). Temporary SQLite files and offline DDL only — no shared or live
database."""

from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.db.models  # noqa: F401
from app.jobs.models import Job

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "0013_customer_identity_mapping"
PACKAGE_COLUMNS = {"package_id", "package_version", "quantity"}


def _config(url: str, **x: str) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    if x:  # `alembic -x key=value`, as in test_schema_migration
        config.cmd_opts = Namespace(x=[f"{key}={value}" for key, value in x.items()])  # type: ignore[assignment]
    return config


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'migrate.db'}"


def _job(job_id: str, **package: object) -> Job:
    return Job(id=job_id, customer_name="C", service_category="Cleaning", package_name="Deep Home Cleaning",
               address="A", area="B", latitude=12.9, longitude=77.6, scheduled_at=datetime.now(UTC),
               estimated_duration_minutes=60, priority="normal", status="requested", **package)


def _columns(url: str) -> dict[str, dict[str, object]]:
    return {c["name"]: c for c in inspect(create_engine(url)).get_columns("jobs")}


def test_upgrade_adds_three_nullable_columns_and_keeps_existing_jobs(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, PREVIOUS)
    with Session(create_engine(sqlite_url)) as session:
        session.execute(text(
            "INSERT INTO jobs (id, customer_name, service_category, package_name, address, area, latitude, "
            "longitude, scheduled_at, estimated_duration_minutes, priority, status, created_at, updated_at) "
            "VALUES ('legacy-1', 'C', 'Cleaning', 'Deep Home Cleaning', 'A', 'B', 12.9, 77.6, "
            "'2030-01-02 04:30:00', 240, 'normal', 'requested', '2030-01-01 00:00:00', '2030-01-01 00:00:00')"))
        session.commit()

    command.upgrade(config, "head")
    columns = _columns(sqlite_url)
    assert PACKAGE_COLUMNS <= set(columns)
    assert all(columns[name]["nullable"] for name in PACKAGE_COLUMNS)
    with create_engine(sqlite_url).connect() as connection:
        row = connection.execute(text(
            "SELECT package_name, estimated_duration_minutes, package_id, package_version, quantity "
            "FROM jobs WHERE id = 'legacy-1'")).one()
    assert tuple(row) == ("Deep Home Cleaning", 240, None, None, None)


@pytest.mark.parametrize("package", [
    {"package_id": "bathroom-basic", "package_version": None, "quantity": 1},
    {"package_id": "bathroom-basic", "package_version": 1, "quantity": None},
    {"package_id": None, "package_version": 1, "quantity": None},
    {"package_id": None, "package_version": None, "quantity": 1},
    {"package_id": "bathroom-basic", "package_version": 1, "quantity": 0},
], ids=["no-version", "no-quantity", "version-only", "quantity-only", "zero-quantity"])
def test_constraints_reject_incomplete_or_non_positive_package_fields(sqlite_url: str,
                                                                       package: dict[str, object]) -> None:
    command.upgrade(_config(sqlite_url), "head")
    with Session(create_engine(sqlite_url)) as session:
        session.add(_job("j-bad", **package))
        with pytest.raises(IntegrityError):
            session.commit()


def test_constraints_accept_legacy_and_complete_package_rows(sqlite_url: str) -> None:
    command.upgrade(_config(sqlite_url), "head")
    with Session(create_engine(sqlite_url)) as session:
        session.add(_job("j-legacy"))
        session.add(_job("j-package", package_id="bathroom-basic", package_version=1, quantity=1))
        session.commit()


def test_downgrade_without_package_jobs_is_clean_and_reupgrades(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    with Session(create_engine(sqlite_url)) as session:
        session.add(_job("j-legacy"))
        session.commit()
    command.downgrade(config, PREVIOUS)
    assert not PACKAGE_COLUMNS & set(_columns(sqlite_url))
    with create_engine(sqlite_url).connect() as connection:
        assert connection.execute(text("SELECT id FROM jobs")).scalars().all() == ["j-legacy"]
    command.upgrade(config, "head")
    assert PACKAGE_COLUMNS <= set(_columns(sqlite_url))


def test_downgrade_refuses_to_drop_package_jobs_without_the_flag(sqlite_url: str) -> None:
    config = _config(sqlite_url)
    command.upgrade(config, "head")
    with Session(create_engine(sqlite_url)) as session:
        session.add(_job("j-package", package_id="bathroom-basic", package_version=1, quantity=1))
        session.commit()
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0014"):
        command.downgrade(config, PREVIOUS)
    # A refusal changes nothing.
    assert PACKAGE_COLUMNS <= set(_columns(sqlite_url))

    command.downgrade(_config(sqlite_url, discard_job_package_fields="true"), PREVIOUS)
    assert not PACKAGE_COLUMNS & set(_columns(sqlite_url))
    with create_engine(sqlite_url).connect() as connection:
        # The job itself is kept, with its snapshot.
        assert connection.execute(text("SELECT id, package_name FROM jobs")).all() == [
            ("j-package", "Deep Home Cleaning")]


def test_offline_ddl_renders_and_offline_downgrade_needs_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    url = "postgresql+psycopg://u:p@127.0.0.1:1/none"
    command.upgrade(_config(url), f"{PREVIOUS}:0014_job_package_fields", sql=True)
    ddl = capsys.readouterr().out
    for expected in ("ALTER TABLE jobs ADD COLUMN package_id VARCHAR(100)",
                     "ALTER TABLE jobs ADD COLUMN package_version INTEGER",
                     "ALTER TABLE jobs ADD COLUMN quantity INTEGER",
                     "ck_jobs_package_fields_complete", "ck_jobs_quantity_positive"):
        assert expected in ddl, expected
    span = f"0014_job_package_fields:{PREVIOUS}"
    with pytest.raises(RuntimeError, match="discard_job_package_fields"):
        command.downgrade(_config(url), span, sql=True)
    command.downgrade(_config(url, discard_job_package_fields="true"), span, sql=True)
    assert "DROP COLUMN package_id" in capsys.readouterr().out
